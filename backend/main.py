import json
import hashlib
import html
import math
import secrets
import unicodedata
import asyncio
import logging
from pathlib import Path
from database import engine, SessionLocal
from fastapi import FastAPI, Depends, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import create_engine, inspect as sqlalchemy_inspect, text
from models import (Base, User, Athlete, Squadra, Impostazioni, Gara, PuntiEvento, League,
                    Messaggio, squadra_atleti, EventoCatalogo, CompetizioneLega,
                    EventoLega, RosaCompetizione, PuntiCompetizione, RisultatoPartecipante,
                    ClassificaCompetizione, CorrezioneRisultato, TransazioneMercato,
                    RisultatoGaraFinale)
from schemas import (UserCreate, UserLogin, PasswordResetRequest, PasswordResetConfirm, Token, AggiornaPrezzoRequest, AggiungiEmailRequest,
                     LeagueCreate, AggiungiAtletaManualeRequest, EventoCatalogoCreate,
                     SelezionaEventoRequest, AssociaEventoLegheRequest,
                     CorrezioneRisultatoRequest)
from passlib.context import CryptContext
from jose import JWTError, jwt
from datetime import datetime, timedelta, timezone

import requests as http_requests
import secrets as secrets_lib
import os
import uuid
from urllib.parse import quote, urlparse
from live_results import (final_classification_links, match_unique_athlete,
                          normalize_name, parse_final_classification, points_for_place)

logger = logging.getLogger(__name__)
ROLLERGAMES_HEADERS = {"User-Agent": "Mozilla/5.0"}

def nuova_chiave_operazione(value):
    return value.strip() if isinstance(value, str) and value.strip() else str(uuid.uuid4())

def invia_email_verifica(destinatario: str, username: str, token: str):
    BACKEND_URL = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000")
    url_verifica = f"{BACKEND_URL}/verifica-email?token={token}"
    try:
        risposta = http_requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {os.environ.get('RESEND_API_KEY')}"},
            json={
                "from": "FantaRoller <noreply@mail.fantaroller.it>",
                "to": [destinatario],
                "subject": "Conferma la tua email su FantaRoller",
                "html": f"<p>Ciao {username}!</p><p>Clicca qui per confermare la tua email:</p><p><a href='{url_verifica}'>Conferma Email</a></p>"
            }
        )
        print(f"Resend status: {risposta.status_code} - risposta: {risposta.text}")
    except Exception as e:
        print(f"Errore invio email: {e}")

def invia_email_recupero_password(destinatario: str, username: str, token: str):
    if os.environ.get("FANTAROLLER_LOCAL_TEST") == "1":
        return False
    frontend_url = os.environ.get("FRONTEND_URL", "https://www.fantaroller.it").rstrip("/")
    link_recupero = f"{frontend_url}/?reset_password={quote(token, safe='')}"
    try:
        risposta = http_requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {os.environ.get('RESEND_API_KEY')}"},
            json={
                "from": "FantaRoller <noreply@mail.fantaroller.it>",
                "to": [destinatario],
                "subject": "Recupera la password di FantaRoller",
                "html": (
                    f"<p>Ciao {html.escape(username)}!</p>"
                    f"<p>Hai richiesto di reimpostare la password di FantaRoller.</p>"
                    f"<p><a href=\"{html.escape(link_recupero, quote=True)}\">Scegli una nuova password</a></p>"
                    "<p>Il link scade tra un'ora. Se non hai richiesto tu il recupero, ignora questa email.</p>"
                ),
            },
            timeout=10,
        )
        return risposta.ok
    except Exception as e:
        print(f"Errore invio email di recupero: {e}")
        return False

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def ensure_athlete_listone_columns():
    """Create new tables and add columns under a single startup migration lock."""
    with engine.begin() as connection:
        is_postgresql = connection.dialect.name == "postgresql"
        if is_postgresql:
            # A transaction-scoped lock makes concurrent app startups re-check
            # the schema one at a time; it is released automatically on commit/rollback.
            connection.execute(text("SELECT pg_advisory_xact_lock(20271027, 1)"))
        elif connection.dialect.name == "sqlite":
            # sqlite3's legacy transaction mode otherwise may auto-commit DDL.
            # Begin eagerly so a later index error rolls back added columns too.
            connection.exec_driver_sql("BEGIN IMMEDIATE")

        # Serialize both check-first table creation and additive column/index changes.
        Base.metadata.create_all(bind=connection)

        user_columns = {
            column["name"]
            for column in sqlalchemy_inspect(connection).get_columns("users")
        }
        new_user_columns = {
            "password_reset_token_hash": "VARCHAR",
            "password_reset_expires_at": "TIMESTAMP WITH TIME ZONE" if is_postgresql else "DATETIME",
            "password_version": "INTEGER NOT NULL DEFAULT 0",
        }
        for name, sql_type in new_user_columns.items():
            if name not in user_columns:
                if is_postgresql:
                    connection.execute(text(
                        f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {name} {sql_type}"
                    ))
                else:
                    connection.execute(text(f"ALTER TABLE users ADD COLUMN {name} {sql_type}"))
        columns = {
            column["name"]
            for column in sqlalchemy_inspect(connection).get_columns("athletes")
        }
        new_columns = {
            "tessera": "VARCHAR",
            "sesso": "VARCHAR",
            "categoria_2027": "VARCHAR",
            "valutazione": "FLOAT",
            "gare_storiche": "INTEGER",
        }
        for name, sql_type in new_columns.items():
            if name not in columns:
                if is_postgresql:
                    connection.execute(text(
                        f"ALTER TABLE athletes ADD COLUMN IF NOT EXISTS {name} {sql_type}"
                    ))
                else:
                    connection.execute(text(f"ALTER TABLE athletes ADD COLUMN {name} {sql_type}"))

        league_columns = {
            column["name"]
            for column in sqlalchemy_inspect(connection).get_columns("leagues")
        }
        if "modalita_economica" not in league_columns:
            if is_postgresql:
                connection.execute(text(
                    "ALTER TABLE leagues ADD COLUMN IF NOT EXISTS modalita_economica VARCHAR DEFAULT 'continuita'"
                ))
            else:
                connection.execute(text(
                    "ALTER TABLE leagues ADD COLUMN modalita_economica VARCHAR DEFAULT 'continuita'"
                ))

        competition_columns = {
            column["name"]
            for column in sqlalchemy_inspect(connection).get_columns("competizioni_leghe")
        }
        new_competition_columns = {
            "finalizzato_da": "INTEGER",
            "finalizzato_il": "TIMESTAMP WITH TIME ZONE" if is_postgresql else "DATETIME",
        }
        for name, sql_type in new_competition_columns.items():
            if name not in competition_columns:
                if is_postgresql:
                    connection.execute(text(
                        f"ALTER TABLE competizioni_leghe ADD COLUMN IF NOT EXISTS {name} {sql_type}"
                    ))
                else:
                    connection.execute(text(
                        f"ALTER TABLE competizioni_leghe ADD COLUMN {name} {sql_type}"
                    ))

        indexes = sqlalchemy_inspect(connection).get_indexes("athletes")
        tessera_index = next(
            (index for index in indexes if index["name"] == "uq_athletes_tessera"),
            None,
        )
        if tessera_index:
            if tessera_index.get("column_names") != ["tessera"] or not tessera_index.get("unique"):
                raise RuntimeError(
                    "L'indice uq_athletes_tessera esiste ma non è univoco sulla sola colonna tessera"
                )
        else:
            connection.execute(text(
                "CREATE UNIQUE INDEX uq_athletes_tessera ON athletes (tessera)"
            ))


ensure_athlete_listone_columns()

SECRET_KEY = os.environ.get("SECRET_KEY", "fantaroller2026")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 365

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/login/")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def crea_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def get_utente_corrente(token: str = Depends(oauth2_scheme), db=Depends(get_db)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if username is None:
            raise HTTPException(status_code=401, detail="Token non valido")
    except JWTError:
        raise HTTPException(status_code=401, detail="Token non valido")
    utente = db.query(User).filter(User.username == username).first()
    if utente is None:
        raise HTTPException(status_code=401, detail="Utente non trovato")
    if utente.password_version and payload.get("password_version") != utente.password_version:
        raise HTTPException(status_code=401, detail="Password modificata; accedi di nuovo")
    return utente

@app.get("/")
def home():
    return {"message": "Fantaroller online!"}

@app.post("/register/")
def register_user(user: UserCreate, db=Depends(get_db)):
    if len(user.username) < 3:
        raise HTTPException(status_code=400, detail="Username troppo corto (min 3 caratteri)")
    if len(user.username) > 20:
        raise HTTPException(status_code=400, detail="Username troppo lungo (max 20 caratteri)")
    if len(user.password) < 4:
        raise HTTPException(status_code=400, detail="Password troppo corta (min 4 caratteri)")
    if len(user.password) > 30:
        raise HTTPException(status_code=400, detail="Password troppo lunga (max 30 caratteri)")
    esistente = db.query(User).filter(User.username == user.username).first()
    if esistente:
        raise HTTPException(status_code=400, detail="Username già esistente")
    email_esistente = db.query(User).filter(User.email == user.email).first()
    if email_esistente:
        raise HTTPException(status_code=400, detail="Email già registrata")
    hashed = pwd_context.hash(user.password)
    token = secrets_lib.token_urlsafe(32)
    nuovo = User(username=user.username, email=user.email, password=hashed, email_verificata=0, token_verifica=token)
    db.add(nuovo)
    db.commit()
    invia_email_verifica(user.email, user.username, token)
    return {"message": "Utente creato! Controlla la tua email per confermare l'account."}

@app.get("/atleta/{atleta_id}/statistiche")
def statistiche_atleta(atleta_id: int, db=Depends(get_db)):
    atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
    if not atleta:
        raise HTTPException(status_code=404, detail="Atleta non trovato")
    
    # Punti per evento
    punti_eventi = db.query(PuntiEvento).filter(PuntiEvento.atleta_id == atleta_id).all()
    eventi = [{"evento": p.evento, "punti": p.punti} for p in punti_eventi]
    
    # Quante squadre lo hanno
    from sqlalchemy import text
    count = db.execute(text(f"SELECT COUNT(*) FROM squadra_atleti WHERE atleta_id = {atleta_id}")).scalar()
    
    return {
        "name": atleta.name,
        "categoria": atleta.categoria,
        "categoria_2027": atleta.categoria_2027,
        "sesso": atleta.sesso,
        "tessera": atleta.tessera,
        "valutazione": atleta.valutazione,
        "gare_storiche": atleta.gare_storiche,
        "punti_totali": atleta.punti,
        "gare": atleta.gare,
        "prezzo": atleta.prezzo,
        "eventi": eventi,
        "in_squadre": count
    }


@app.post("/login/", response_model=Token)
def login(user: UserLogin, db=Depends(get_db)):
    utente = db.query(User).filter(User.username == user.username).first()
    if not utente or not pwd_context.verify(user.password, utente.password):
        raise HTTPException(status_code=401, detail="Credenziali errate")
    if not utente.email:
        raise HTTPException(status_code=403, detail="email_mancante")
    if not utente.email_verificata:
        raise HTTPException(status_code=403, detail="email_non_verificata")
    token = crea_token({"sub": utente.username, "password_version": utente.password_version or 0})
    return {"access_token": token, "token_type": "bearer"}

@app.post("/password-reset/request")
def richiedi_recupero_password(req: PasswordResetRequest, db=Depends(get_db)):
    risposta_generica = {
        "message": "Se l'indirizzo è associato a un account verificato, riceverai un link per reimpostare la password."
    }
    utente = db.query(User).filter(User.email.ilike(str(req.email))).with_for_update().first()
    if not utente or not utente.email_verificata:
        return risposta_generica

    now = datetime.now(timezone.utc)
    # Una nuova richiesta sostituisce il token precedente e invia un nuovo link.
    # Conserviamo solo l'hash, quindi il token attivo non può essere riutilizzato
    # per ricostruire il link della richiesta precedente.

    token = secrets_lib.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    utente.password_reset_token_hash = token_hash
    utente.password_reset_expires_at = now + timedelta(hours=1)
    db.commit()

    if not invia_email_recupero_password(utente.email, utente.username, token):
        utente.password_reset_token_hash = None
        utente.password_reset_expires_at = None
        db.commit()
    return risposta_generica

@app.post("/password-reset/confirm")
def conferma_recupero_password(req: PasswordResetConfirm, db=Depends(get_db)):
    token_hash = hashlib.sha256(req.token.encode("utf-8")).hexdigest()
    utente = db.query(User).filter(
        User.password_reset_token_hash == token_hash
    ).with_for_update().first()
    now = datetime.now(timezone.utc)
    scadenza = utente.password_reset_expires_at if utente else None
    if scadenza and scadenza.tzinfo is None:
        scadenza = scadenza.replace(tzinfo=timezone.utc)
    if not utente or not scadenza or scadenza <= now:
        raise HTTPException(status_code=400, detail="Il link non è valido o è scaduto. Richiedi un nuovo link.")

    utente.password = pwd_context.hash(req.password)
    utente.password_version = (utente.password_version or 0) + 1
    utente.password_reset_token_hash = None
    utente.password_reset_expires_at = None
    db.commit()
    return {"message": "Password aggiornata. Ora puoi accedere con la nuova password."}

@app.get("/me/")
def chi_sono(utente=Depends(get_utente_corrente)):
    return {"username": utente.username, "id": utente.id, "is_admin": utente.is_admin}

from fastapi.responses import HTMLResponse

@app.get("/verifica-email", response_class=HTMLResponse)
def verifica_email(token: str, db=Depends(get_db)):
    utente = db.query(User).filter(User.token_verifica == token).first()
    if not utente:
        return "<h2>Link non valido o già usato.</h2>"
    utente.email_verificata = 1
    utente.token_verifica = None
    db.commit()
    return "<h2>✅ Email confermata! Ora puoi fare login su FantaRoller.</h2>"

@app.post("/aggiungi-email")
def aggiungi_email(req: AggiungiEmailRequest, db=Depends(get_db)):
    utente = db.query(User).filter(User.username == req.username).first()
    if not utente or not pwd_context.verify(req.password, utente.password):
        raise HTTPException(status_code=401, detail="Credenziali errate")
    email_esistente = db.query(User).filter(User.email == req.email).first()
    if email_esistente:
        raise HTTPException(status_code=400, detail="Email già registrata")
    token = secrets_lib.token_urlsafe(32)
    utente.email = req.email
    utente.email_verificata = 0
    utente.token_verifica = token
    db.commit()
    invia_email_verifica(req.email, utente.username, token)
    return {"message": "Email aggiunta! Controlla la posta per confermare."}

@app.post("/reinvia-verifica")
def reinvia_verifica(req: UserLogin, db=Depends(get_db)):
    utente = db.query(User).filter(User.username == req.username).first()
    if not utente or not pwd_context.verify(req.password, utente.password):
        raise HTTPException(status_code=401, detail="Credenziali errate")
    if not utente.email:
        raise HTTPException(status_code=400, detail="Nessuna email associata")
    token = secrets_lib.token_urlsafe(32)
    utente.token_verifica = token
    db.commit()
    invia_email_verifica(utente.email, utente.username, token)
    return {"message": "Email di verifica reinviata"}

@app.post("/cambia-email")
def cambia_email(req: AggiungiEmailRequest, db=Depends(get_db)):
    utente = db.query(User).filter(User.username == req.username).first()
    if not utente or not pwd_context.verify(req.password, utente.password):
        raise HTTPException(status_code=401, detail="Credenziali errate")
    email_esistente = db.query(User).filter(User.email == req.email, User.username != req.username).first()
    if email_esistente:
        raise HTTPException(status_code=400, detail="Email già registrata da un altro utente")
    token = secrets_lib.token_urlsafe(32)
    utente.email = req.email
    utente.email_verificata = 0
    utente.token_verifica = token
    db.commit()
    invia_email_verifica(req.email, utente.username, token)
    return {"message": "Email aggiornata! Controlla la posta per confermare."}

# Migrazione email non più necessaria: il nuovo schema viene creato direttamente dai models.

@app.post("/import-athletes")
def import_athletes(
    dry_run: bool = True,
    utente=Depends(get_utente_corrente),
    db=Depends(get_db),
):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")

    category_groups = {
        "RA1": "Ragazzi",
        "RA2": "Ragazzi",
        "AL1": "Allievi",
        "AL2": "Allievi",
        "JU1": "Junior",
        "JU2": "Junior",
        "SE": "Senior",
    }
    old_category_groups = {
        "R12": "Ragazzi",
        "R1": "Ragazzi",
        "RA": "Ragazzi",
        "AL": "Allievi",
        "JU": "Junior",
        "SE": "Senior",
    }

    def market_category(group, sex):
        if group == "Ragazzi":
            return "Ragazzi Maschi" if sex == "M" else "Ragazze Femminile"
        if group == "Allievi":
            return "Allievi Maschi" if sex == "M" else "Allieve Femminile"
        if group == "Junior":
            return "Junior Maschi" if sex == "M" else "Junior Femminile"
        return "Senior Maschi" if sex == "M" else "Senior Femminile"

    def normalize_name(value):
        value = unicodedata.normalize("NFKC", value)
        return " ".join(value.casefold().split())

    try:
        repository_listone = Path(__file__).resolve().parent.parent / "scraper" / "listone.json"
        source_path = repository_listone if repository_listone.is_file() else Path(__file__).resolve().parent / "listone.json"
        with source_path.open("r", encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, list) or not data:
            raise HTTPException(status_code=400, detail="Il listone deve essere una lista non vuota")

        required = {
            "tessera", "nome", "sesso", "valutazione", "prezzo",
            "categoria_2026", "categoria_2027", "gare",
        }
        seen_tessere = set()
        for position, record in enumerate(data, start=1):
            if not isinstance(record, dict) or not required.issubset(record):
                raise HTTPException(status_code=400, detail=f"Record {position}: campi listone mancanti")
            if isinstance(record["tessera"], bool) or not isinstance(record["tessera"], (str, int)):
                raise HTTPException(status_code=400, detail=f"Tessera non valida al record {position}")
            tessera = str(record["tessera"]).strip()
            nome = record["nome"]
            sesso = record["sesso"]
            category_code = record["categoria_2027"]
            if not tessera or tessera in seen_tessere:
                raise HTTPException(status_code=400, detail=f"Tessera vuota o duplicata al record {position}")
            seen_tessere.add(tessera)
            if not isinstance(nome, str) or not nome.strip():
                raise HTTPException(status_code=400, detail=f"Nome non valido al record {position}")
            if sesso not in {"M", "F"}:
                raise HTTPException(status_code=400, detail=f"Sesso non valido al record {position}")
            if category_code not in category_groups:
                raise HTTPException(status_code=400, detail=f"Categoria 2027 non valida al record {position}")
            if isinstance(record["prezzo"], bool) or not isinstance(record["prezzo"], int) or record["prezzo"] < 0:
                raise HTTPException(status_code=400, detail=f"Prezzo non valido al record {position}")
            if isinstance(record["gare"], bool) or not isinstance(record["gare"], int) or record["gare"] < 0:
                raise HTTPException(status_code=400, detail=f"Numero gare non valido al record {position}")
            if isinstance(record["valutazione"], bool) or not isinstance(record["valutazione"], (int, float)) or not math.isfinite(record["valutazione"]):
                raise HTTPException(status_code=400, detail=f"Valutazione non valida al record {position}")

        athletes = db.query(Athlete).all()
        by_tessera = {athlete.tessera: athlete for athlete in athletes if athlete.tessera}
        by_name_category = {}
        for athlete in athletes:
            key = normalize_name(athlete.name or "")
            by_name_category.setdefault((key, athlete.categoria), []).append(athlete)

        plans = []
        claimed_ids = set()
        reserved_tessera_ids = {
            by_tessera[str(record["tessera"])].id
            for record in data
            if str(record["tessera"]) in by_tessera
        }
        ambiguous = []
        for record in data:
            name_key = normalize_name(record["nome"])
            group_2027 = category_groups[record["categoria_2027"]]
            category_2027 = market_category(group_2027, record["sesso"])
            old_group = old_category_groups.get(record["categoria_2026"])
            old_category = market_category(old_group, record["sesso"]) if old_group else None

            athlete = by_tessera.get(str(record["tessera"]))
            if athlete and athlete.id in claimed_ids:
                athlete = None
            if athlete is None:
                categories = tuple(dict.fromkeys(
                    category for category in (old_category, category_2027) if category
                ))
                candidates = {
                    candidate.id: candidate
                    for category in categories
                    for candidate in by_name_category.get((name_key, category), [])
                    if candidate.id not in claimed_ids and candidate.id not in reserved_tessera_ids
                }
                if len(candidates) == 1:
                    athlete = next(iter(candidates.values()))
                elif len(candidates) > 1:
                    ambiguous.append({
                        "nome": record["nome"],
                        "tessera": str(record["tessera"]),
                        "candidati": [
                            {"atleta_id": candidate.id, "nome": candidate.name, "categoria": candidate.categoria, "tessera": candidate.tessera}
                            for candidate in sorted(candidates.values(), key=lambda item: item.id)
                        ],
                    })
            if athlete:
                claimed_ids.add(athlete.id)
            plans.append((record, athlete, category_2027))

        stale_unmatched = [athlete for athlete in athletes if athlete.id not in claimed_ids]
        stale = [athlete for athlete in stale_unmatched if athlete.visibile]
        stale_ids = {athlete.id for athlete in stale_unmatched}
        stale_squad_links = db.query(
            squadra_atleti.c.atleta_id,
            Squadra.id.label("squadra_id"),
            Squadra.nome.label("squadra"),
            Squadra.league_id.label("league_id"),
        ).join(Squadra, Squadra.id == squadra_atleti.c.squadra_id).filter(
            squadra_atleti.c.atleta_id.in_(stale_ids)
        ).order_by(squadra_atleti.c.atleta_id, Squadra.id).all() if stale_ids else []
        created_count = sum(1 for _, athlete, _ in plans if athlete is None)
        matched_count = len(plans) - created_count
        athlete_by_id = {athlete.id: athlete for athlete in stale_unmatched}
        roster_records = [
            {
                "atleta_id": athlete_id,
                "nome": athlete_by_id[athlete_id].name,
                "categoria": athlete_by_id[athlete_id].categoria,
                "tessera": athlete_by_id[athlete_id].tessera,
                "squadra_id": squadra_id,
                "squadra": squadra,
                "league_id": league_id,
            }
            for athlete_id, squadra_id, squadra, league_id in stale_squad_links
        ]
        planned_categories = {
            athlete.id: category
            for _, athlete, category in plans
            if athlete is not None
        }
        category_overflows = []
        listone_squads = db.query(Squadra, League).join(
            League, Squadra.league_id == League.id
        ).filter(League.modalita == "listone").all()
        for squad, league in listone_squads:
            current_counts = {}
            planned_counts = {}
            for athlete in squad.atleti:
                current_category = athlete.categoria
                planned_category = planned_categories.get(athlete.id, current_category)
                current_counts[current_category] = current_counts.get(current_category, 0) + 1
                planned_counts[planned_category] = planned_counts.get(planned_category, 0) + 1

            limit = league.atleti_per_categoria
            for category, count in sorted(planned_counts.items(), key=lambda item: str(item[0])):
                if count > limit and count > current_counts.get(category, 0):
                    category_overflows.append({
                        "league_id": league.id,
                        "lega": league.nome,
                        "squadra_id": squad.id,
                        "squadra": squad.nome,
                        "categoria": category,
                        "numero_atleti": count,
                        "limite": limit,
                    })

        importabile = not ambiguous and not roster_records and not category_overflows
        summary = {
            "modalita": "anteprima" if dry_run else "importazione",
            "importabile": importabile,
            "atleti_listone": len(data),
            "atleti_aggiornati": matched_count,
            "atleti_nuovi": created_count,
            "atleti_fuori_listone_da_nascondere": len(stale),
            "corrispondenze_ambigue": len(ambiguous),
            "ambigui": ambiguous,
            "atleti_in_rosa_non_abbinati": roster_records,
            "superamenti_limite_categorie": category_overflows,
        }
        if dry_run:
            return summary

        if not importabile:
            issues = []
            if ambiguous:
                issues.append("alcuni nomi corrispondono a più atleti esistenti")
            if roster_records:
                issues.append("alcuni atleti fuori listone sono ancora presenti nelle rose")
            if category_overflows:
                issues.append("l'importazione supererebbe il limite di categoria in alcune rose listone")
            raise HTTPException(
                status_code=409,
                detail={"message": "Importazione annullata: " + "; ".join(issues), "anteprima": summary},
            )

        for record, athlete, category in plans:
            if athlete is None:
                athlete = Athlete(
                    name=record["nome"].strip(),
                    categoria=category,
                    punti=0,
                    prezzo=record["prezzo"],
                    gare=0,
                    malus=0,
                    visibile=1,
                )
                db.add(athlete)
            else:
                athlete.name = record["nome"].strip()
                athlete.categoria = category
                athlete.prezzo = record["prezzo"]
                athlete.visibile = 1

            athlete.tessera = str(record["tessera"]).strip()
            athlete.sesso = record["sesso"]
            athlete.categoria_2027 = record["categoria_2027"]
            athlete.valutazione = float(record["valutazione"])
            athlete.gare_storiche = record["gare"]

        for athlete in stale:
            athlete.visibile = 0

        db.commit()
        summary["message"] = "Listone 2027 importato; rose, punti e relazioni sono stati conservati"
        return summary
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Errore importazione listone 2027: {e}")
        raise HTTPException(status_code=500, detail="Errore durante l'importazione del listone 2027") from e

@app.delete("/reset-athletes")
def reset_athletes(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    raise HTTPException(status_code=410, detail="Reset globale disattivato; usa le transizioni di competizione per lega")

@app.get("/athletes/")
def lista_atleti(db=Depends(get_db)):
    atleti = db.query(Athlete).filter(Athlete.visibile == 1).all()
    return atleti

@app.post("/squadra/crea")
def crea_squadra(nome: str, league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    if lega not in utente.leghe:
        raise HTTPException(status_code=403, detail="Non sei membro di questa lega")
    comp = competizione_corrente(db, league_id)
    if comp and comp.fase in {"mercato_chiuso", "in_corso", "risultati_inseriti", "punteggi_calcolati"}:
        raise HTTPException(status_code=409, detail="Non puoi creare una squadra mentre la competizione è bloccata")
    esistente = db.query(Squadra).filter(Squadra.user_id == utente.id, Squadra.league_id == league_id).first()
    if esistente:
        raise HTTPException(status_code=400, detail="Hai già una squadra in questa lega")
    squadra = Squadra(user_id=utente.id, league_id=league_id, nome=nome, budget=lega.crediti_iniziali, punti_bonus=0, is_new=0)
    db.add(squadra)
    db.commit()
    return {"message": f"Squadra '{nome}' creata!"}

@app.post("/squadra/acquista/{atleta_id}")
def acquista_atleta(atleta_id: int, league_id: int, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).with_for_update().first()
    if not lega or lega.modalita != "listone":
        raise HTTPException(status_code=400, detail="Questa lega non usa il mercato a listone")
    squadra = db.query(Squadra).filter(
        Squadra.user_id == utente.id, Squadra.league_id == league_id
    ).with_for_update().first()
    if not squadra:
        raise HTTPException(status_code=400, detail="Crea prima una squadra in questa lega")
    if not lega.mercato_aperto:
        raise HTTPException(status_code=400, detail="Il mercato è chiuso!")
    comp = competizione_corrente(db, lega.id)
    if comp and comp.fase != "mercato_aperto":
        raise HTTPException(status_code=400, detail="La fase della competizione non consente acquisti")
    key = nuova_chiave_operazione(idempotency_key)
    if len(key) > 160:
        raise HTTPException(status_code=400, detail="Chiave operazione non valida")
    previous = db.query(TransazioneMercato).filter_by(chiave_idempotenza=key).first()
    if previous:
        if (previous.league_id, previous.squadra_id, previous.atleta_id, previous.tipo) != (league_id, squadra.id, atleta_id, "acquisto"):
            raise HTTPException(status_code=409, detail="Chiave operazione già usata per un'altra richiesta")
        return {"message": "Acquisto già registrato", "budget_rimasto": squadra.budget}
    atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
    if not atleta or not atleta.visibile:
        raise HTTPException(status_code=404, detail="Atleta non trovato o non disponibile")
    if atleta in squadra.atleti:
        raise HTTPException(status_code=400, detail="Atleta già in squadra")
    limite_totale = lega.atleti_per_categoria * 8
    if len(squadra.atleti) >= limite_totale:
        raise HTTPException(status_code=400, detail="Squadra completa!")
    if sum(1 for a in squadra.atleti if a.categoria == atleta.categoria) >= lega.atleti_per_categoria:
        raise HTTPException(status_code=400, detail=f"Hai già {lega.atleti_per_categoria} atleti in {atleta.categoria}")
    if squadra.budget < atleta.prezzo:
        raise HTTPException(status_code=400, detail="Budget insufficiente")
    try:
        prezzo = atleta.prezzo
        squadra.atleti.append(atleta)
        squadra.budget -= prezzo
        db.flush()
        db.execute(text(
            "UPDATE squadra_atleti SET prezzo_pagato = :prezzo WHERE squadra_id = :sid AND atleta_id = :aid"
        ), {"prezzo": prezzo, "sid": squadra.id, "aid": atleta.id})
        db.add(TransazioneMercato(
            chiave_idempotenza=key, league_id=lega.id, squadra_id=squadra.id,
            atleta_id=atleta.id, competizione_id=comp.id if comp else None,
            tipo="acquisto", prezzo=prezzo,
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"message": f"{atleta.name} acquistato!", "budget_rimasto": squadra.budget}

@app.get("/squadra/")
def vedi_squadra(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    squadra = db.query(Squadra).filter(Squadra.user_id == utente.id, Squadra.league_id == league_id).first()
    if not squadra:
        raise HTTPException(status_code=404, detail="Nessuna squadra trovata")
    return {
        "nome": squadra.nome,
        "budget": squadra.budget,
        "is_new": squadra.is_new or 0,
        "transazioni": [{
            "atleta": transaction.atleta.name if transaction.atleta_id else "",
            "tipo": transaction.tipo,
            "prezzo": transaction.prezzo,
            "plusvalenza": transaction.plusvalenza,
            "data": transaction.creato_il.isoformat(),
        } for transaction in db.query(TransazioneMercato).filter(
            TransazioneMercato.squadra_id == squadra.id,
            TransazioneMercato.league_id == league_id,
        ).order_by(TransazioneMercato.creato_il.desc()).all()],
        "plusvalenza_realizzata": sum(
            transaction.plusvalenza or 0 for transaction in db.query(TransazioneMercato).filter(
                TransazioneMercato.squadra_id == squadra.id,
                TransazioneMercato.league_id == league_id,
                TransazioneMercato.tipo == "vendita",
                TransazioneMercato.plusvalenza.isnot(None),
            ).all()
        ) if squadra.lega.modalita == "listone" else None,
        "atleti": [{
            "id": a.id,
            "name": a.name,
            "categoria": a.categoria,
            "prezzo": db.execute(text(
                "SELECT COALESCE(NULLIF(prezzo_pagato, 0), :prezzo) FROM squadra_atleti WHERE squadra_id = :sid AND atleta_id = :aid"
            ), {"prezzo": a.prezzo, "sid": squadra.id, "aid": a.id}).scalar() or a.prezzo,
            "prezzo_corrente": a.prezzo,
            "punti": (db.query(PuntiEvento).filter(
                PuntiEvento.atleta_id == a.id,
                PuntiEvento.evento == "Campionati Italiani Pista 2026"
            ).first() or type('', (), {'punti': 0})()).punti
        } for a in squadra.atleti]
    }

@app.post("/squadra/vendi/{atleta_id}")
def vendi_atleta(atleta_id: int, league_id: int, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    if lega.modalita == "listone" and not lega.mercato_aperto:
        raise HTTPException(status_code=400, detail="Il mercato è chiuso, non puoi vendere atleti!")
    squadra = db.query(Squadra).filter(Squadra.user_id == utente.id, Squadra.league_id == league_id).with_for_update().first()
    if not squadra:
        raise HTTPException(status_code=400, detail="Nessuna squadra trovata")
    atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
    if not atleta:
        raise HTTPException(status_code=404, detail="Atleta non trovato")
    comp = competizione_corrente(db, lega.id)
    if comp and comp.fase != "mercato_aperto":
        raise HTTPException(status_code=400, detail="La fase della competizione non consente vendite")
    key = nuova_chiave_operazione(idempotency_key)
    if len(key) > 160:
        raise HTTPException(status_code=400, detail="Chiave operazione non valida")
    previous = db.query(TransazioneMercato).filter_by(chiave_idempotenza=key).first()
    if previous:
        if (previous.league_id, previous.squadra_id, previous.atleta_id, previous.tipo) != (league_id, squadra.id, atleta_id, "vendita"):
            raise HTTPException(status_code=409, detail="Chiave operazione già usata per un'altra richiesta")
        return {"message": "Vendita già registrata", "budget_rimasto": squadra.budget}
    if atleta not in squadra.atleti:
        raise HTTPException(status_code=400, detail="Atleta non in squadra")
    paid_price = db.execute(text(
        "SELECT COALESCE(prezzo_pagato, 0) FROM squadra_atleti WHERE squadra_id = :sid AND atleta_id = :aid"
    ), {"sid": squadra.id, "aid": atleta.id}).scalar() or 0
    if paid_price <= 0:
        paid_price = atleta.prezzo
    sale_price = atleta.prezzo if lega.modalita == "listone" else paid_price
    plusvalenza = sale_price - paid_price if lega.modalita == "listone" else None
    try:
        squadra.atleti.remove(atleta)
        squadra.budget += sale_price
        db.add(TransazioneMercato(
            chiave_idempotenza=key, league_id=lega.id, squadra_id=squadra.id,
            atleta_id=atleta.id, competizione_id=comp.id if comp else None,
            tipo="vendita", prezzo=sale_price, plusvalenza=plusvalenza,
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise
    message = f"{atleta.name} venduto!"
    if plusvalenza is not None:
        message += f" Plusvalenza: {plusvalenza:+d} crediti."
    return {"message": message, "budget_rimasto": squadra.budget, "plusvalenza": plusvalenza}

@app.get("/league/stato-mercato")
def stato_mercato_lega(league_id: int, db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    return {"mercato_aperto": bool(lega.mercato_aperto), "modalita": lega.modalita}

@app.post("/league/apri-mercato")
def apri_mercato_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    if utente.id != lega.owner_id and not utente.is_admin:
        raise HTTPException(status_code=403, detail="Solo l'admin della lega può farlo")
    comp = competizione_corrente(db, lega.id)
    if not comp:
        raise HTTPException(status_code=409, detail="L'admin globale deve impostare prima l'evento corrente")
    if comp:
        if comp.fase == "configurata":
            comp.fase = "mercato_aperto"
        elif comp.fase == "mercato_chiuso":
            risultati_presenti = any((
                db.query(PuntiCompetizione.id).filter_by(competizione_id=comp.id).first(),
                db.query(RisultatoPartecipante.id).filter_by(competizione_id=comp.id).first(),
                db.query(ClassificaCompetizione.id).filter_by(competizione_id=comp.id).first(),
            ))
            if risultati_presenti:
                raise HTTPException(status_code=409, detail="Non è possibile riaprire il mercato dopo l'inizio dei risultati")
            # La rosa congelata si può ricostruire alla prossima chiusura del mercato.
            db.query(RosaCompetizione).filter_by(competizione_id=comp.id).delete(synchronize_session=False)
            comp.fase = "mercato_aperto"
        else:
            raise HTTPException(status_code=409, detail="Il mercato può aprirsi solo prima dell'avvio della competizione")
    lega.mercato_aperto = 1
    db.commit()
    return {"message": "Mercato aperto!"}

@app.post("/league/chiudi-mercato")
def chiudi_mercato_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    if utente.id != lega.owner_id and not utente.is_admin:
        raise HTTPException(status_code=403, detail="Solo l'admin della lega può farlo")
    comp = competizione_corrente(db, lega.id)
    if comp:
        if comp.fase != "mercato_aperto":
            raise HTTPException(status_code=409, detail="Il mercato non è nella fase di apertura")
        if db.query(RosaCompetizione.id).filter(RosaCompetizione.competizione_id == comp.id).first():
            raise HTTPException(status_code=409, detail="La rosa della competizione è già stata bloccata")
        squadre = db.query(Squadra).filter(Squadra.league_id == lega.id).all()
        for squadra in squadre:
            prezzi = db.execute(text(
                "SELECT atleta_id, COALESCE(prezzo_pagato, 0) FROM squadra_atleti WHERE squadra_id = :sid"
            ), {"sid": squadra.id}).all()
            for atleta_id, prezzo_pagato in prezzi:
                atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
                if atleta:
                    db.add(RosaCompetizione(competizione_id=comp.id, squadra_id=squadra.id,
                                            squadra_nome=squadra.nome, atleta_id=atleta_id, atleta_nome=atleta.name,
                                            categoria=atleta.categoria, prezzo_pagato=prezzo_pagato))
        comp.fase = "mercato_chiuso"
    lega.mercato_aperto = 0
    db.commit()
    return {"message": "Mercato chiuso!"}


@app.post("/admin/mercati-globali/{azione}")
def gestisci_mercati_globali(azione: str, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    if azione not in {"apri", "chiudi"}:
        raise HTTPException(status_code=404, detail="Azione non valida")

    leghe = db.query(League).order_by(League.id).with_for_update().all()
    aggiornate = 0
    ignorate = []
    try:
        for lega in leghe:
            comp = competizione_corrente(db, lega.id)
            if azione == "apri":
                if comp and comp.fase == "mercato_chiuso":
                    risultati_presenti = any((
                        db.query(PuntiCompetizione.id).filter_by(competizione_id=comp.id).first(),
                        db.query(RisultatoPartecipante.id).filter_by(competizione_id=comp.id).first(),
                        db.query(ClassificaCompetizione.id).filter_by(competizione_id=comp.id).first(),
                    ))
                    if risultati_presenti:
                        ignorate.append({"lega": lega.nome, "motivo": "risultati già presenti"})
                        continue
                    db.query(RosaCompetizione).filter_by(competizione_id=comp.id).delete(synchronize_session=False)
                    comp.fase = "mercato_aperto"
                elif comp and comp.fase == "configurata":
                    comp.fase = "mercato_aperto"
                elif comp and comp.fase != "mercato_aperto":
                    ignorate.append({"lega": lega.nome, "motivo": f"competizione in fase {comp.fase}"})
                    continue
                if lega.mercato_aperto != 1:
                    lega.mercato_aperto = 1
                    aggiornate += 1
                elif not comp or comp.fase == "mercato_aperto":
                    aggiornate += 1
            else:
                if comp and comp.fase != "mercato_aperto":
                    ignorate.append({"lega": lega.nome, "motivo": f"competizione in fase {comp.fase}"})
                    continue
                if comp and db.query(RosaCompetizione.id).filter_by(competizione_id=comp.id).first():
                    ignorate.append({"lega": lega.nome, "motivo": "fotografia della rosa già presente"})
                    continue
                if comp:
                    squadre = db.query(Squadra).filter_by(league_id=lega.id).all()
                    for squadra in squadre:
                        prezzi = db.execute(text(
                            "SELECT atleta_id, COALESCE(prezzo_pagato, 0) FROM squadra_atleti WHERE squadra_id = :sid"
                        ), {"sid": squadra.id}).all()
                        for atleta_id, prezzo_pagato in prezzi:
                            atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
                            if atleta:
                                db.add(RosaCompetizione(competizione_id=comp.id, squadra_id=squadra.id,
                                                        squadra_nome=squadra.nome, atleta_id=atleta_id,
                                                        atleta_nome=atleta.name, categoria=atleta.categoria,
                                                        prezzo_pagato=prezzo_pagato))
                    comp.fase = "mercato_chiuso"
                lega.mercato_aperto = 0
                aggiornate += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    verbo = "aperti" if azione == "apri" else "chiusi"
    return {"message": f"Mercati {verbo} per {aggiornate} leghe.",
            "aggiornate": aggiornate, "ignorate": ignorate}


@app.post("/admin/set-admin/{username}")
def set_admin(username: str, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    utente = db.query(User).filter(User.username == username).first()
    if not utente:
        raise HTTPException(status_code=404, detail="Utente non trovato")
    utente.is_admin = 1
    db.commit()
    return {"message": f"{username} è ora admin"}
   
@app.post("/admin/init")
def init_db(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    imp = db.query(Impostazioni).first()
    if not imp:
        db.add(Impostazioni(id=1, mercato_aperto=1))
        db.commit()
        return {"message": "Database inizializzato"}
    return {"message": "Già inizializzato"}

@app.get("/admin/debug-impostazioni")
def debug_impostazioni(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    imp = db.query(Impostazioni).all()
    return [{"id": i.id, "mercato_aperto": i.mercato_aperto} for i in imp]

@app.get("/classifica/eventi")
def lista_eventi(db=Depends(get_db)):
    eventi = db.query(PuntiEvento.evento).distinct().all()
    return [e[0] for e in eventi]

@app.get("/eventi")
def lista_eventi(db=Depends(get_db)):

    eventi = db.query(Gara.evento).distinct().all()

    return [e[0] for e in eventi]

    
@app.post("/admin/aggiungi-gara")
def aggiungi_gara(url: str, categoria: str, moltiplicatore: float, evento: str, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    nuova_gara = Gara(url=url, categoria=categoria, moltiplicatore=str(moltiplicatore), evento=evento)
    db.add(nuova_gara)
    db.commit()
    return {"message": "Gara aggiunta!"}

@app.get("/admin/gare")
def lista_gare(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    gare = db.query(Gara).all()
    return gare

@app.delete("/admin/gara/{gara_id}")
def elimina_gara(gara_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    gara = db.query(Gara).filter(Gara.id == gara_id).first()
    if not gara:
        raise HTTPException(status_code=404, detail="Gara non trovata")
    db.delete(gara)
    db.commit()
    return {"message": "Gara eliminata"}

@app.post("/admin/calcola-punti")
def calcola_punti(evento: str = None, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    finalized_query = db.query(CompetizioneLega).filter(CompetizioneLega.fase == "finalizzato")
    if evento:
        finalized_query = finalized_query.join(EventoCatalogo).filter(EventoCatalogo.nome == evento)
    if finalized_query.first():
        raise HTTPException(status_code=409, detail="I risultati di una competizione finalizzata sono immutabili; usa la procedura di correzione admin")
    import requests
    from bs4 import BeautifulSoup
    import re
    from collections import defaultdict

    gare = db.query(Gara).filter(Gara.evento == evento).all() if evento else db.query(Gara).all()
    if not gare:
        raise HTTPException(status_code=409, detail="Non ci sono gare configurate da ricalcolare; i punti sono rimasti invariati")

    # Scarica e valida tutte le pagine prima di modificare i punti salvati.
    gare_lette = []
    for gara in gare:
        try:
            response = requests.get(gara.url, timeout=20)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            risultati = []
            pettorali_nomi = {}
            sanzioni_trovate = set()
            for row in soup.find_all("tr"):
                cols = row.find_all("td")
                if len(cols) > 3:
                    posizione = cols[0].text.strip()
                    pettorale = cols[1].text.strip()
                    nome = cols[2].text.strip()
                    if pettorale.isdigit() and nome:
                        pettorali_nomi[pettorale] = nome
                        if posizione.isdigit() and int(posizione) > 0:
                            risultati.append((int(posizione), pettorale, nome))
                        row_text = normalize_name(" ".join(col.text for col in cols))
                        for penalty, points in (("diffida", 20), ("ammonizione", 10),
                                                ("espulsione", 50), ("squalifica", 50)):
                            if penalty in row_text:
                                sanzioni_trovate.add((pettorale, points))
            if not risultati:
                raise ValueError("la pagina non contiene righe classifica valide")

            testo_pagina = soup.get_text(" ", strip=True)
            for pattern, points in (
                (r"Diffida al n\.\s*(\d+)", 20),
                (r"Ammonizione al n\.\s*(\d+)", 10),
                (r"(?:Espulsione|Squalifica) al n\.\s*(\d+)", 50),
            ):
                sanzioni_trovate.update((bib, points) for bib in re.findall(pattern, testo_pagina, re.IGNORECASE))
            sanzioni = list(sanzioni_trovate)
            gare_lette.append((gara, risultati, pettorali_nomi, sanzioni))
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Risultati non leggibili per la gara {gara.id}; i punti precedenti sono rimasti invariati",
            ) from exc

    atleti = db.query(Athlete).all()
    atleti_per_nome = {}
    atleti_per_id = {athlete.id: athlete for athlete in atleti}
    for athlete in atleti:
        atleti_per_nome.setdefault((athlete.categoria, normalize_name(athlete.name)), athlete)

    punti_calcolati = defaultdict(int)
    categorie_calcolate = {}
    presenze_calcolate = defaultdict(int)
    for gara, risultati, pettorali_nomi, sanzioni in gare_lette:
        atleti_per_pettorale = {}
        atleti_trovati = 0
        for pettorale, nome in pettorali_nomi.items():
            athlete = atleti_per_nome.get((gara.categoria, normalize_name(nome)))
            if athlete:
                atleti_per_pettorale[pettorale] = athlete
                atleti_trovati += 1
        for posizione, pettorale, nome in risultati:
            athlete = atleti_per_nome.get((gara.categoria, normalize_name(nome)))
            if not athlete:
                continue
            key = (athlete.id, gara.evento)
            punti_calcolati[key] += points_for_place(posizione)
            categorie_calcolate.setdefault(key, gara.categoria)
            presenze_calcolate[athlete.id] += 1
            atleti_per_pettorale[pettorale] = athlete
        for pettorale, malus_punti in sanzioni:
            athlete = atleti_per_pettorale.get(pettorale)
            if athlete:
                key = (athlete.id, gara.evento)
                punti_calcolati[key] -= malus_punti
                categorie_calcolate.setdefault(key, gara.categoria)
        if not atleti_trovati:
            raise HTTPException(
                status_code=502,
                detail=f"Nessun atleta della gara {gara.id} corrisponde al listone; i punti precedenti sono rimasti invariati",
            )

    if not punti_calcolati:
        raise HTTPException(status_code=502, detail="Non ci sono punti o sanzioni abbinabili agli atleti; i punti precedenti sono rimasti invariati")

    # Solo dopo aver letto tutte le gare sostituisce i punti, in un'unica transazione.
    try:
        if evento:
            db.query(PuntiEvento).filter(PuntiEvento.evento == evento).delete(synchronize_session=False)
        else:
            db.query(PuntiEvento).delete(synchronize_session=False)

        punti_totali = defaultdict(int)
        gare_totali = defaultdict(int)
        if evento:
            for row in db.query(PuntiEvento).all():
                punti_totali[row.atleta_id] += row.punti
                gare_totali[row.atleta_id] += 1

        for (athlete_id, nome_evento), punti in punti_calcolati.items():
            athlete = atleti_per_id[athlete_id]
            db.add(PuntiEvento(atleta_id=athlete_id, evento=nome_evento,
                               categoria=categorie_calcolate[(athlete_id, nome_evento)], punti=punti))
            punti_totali[athlete_id] += punti
        for athlete in atleti:
            athlete.punti = punti_totali[athlete.id]
            athlete.gare = gare_totali[athlete.id] + presenze_calcolate[athlete.id]
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {"message": "Punti aggiornati!"}


# Migrazione categoria punti evento non più necessaria: il nuovo schema viene creato direttamente dai models.

@app.post("/admin/importa-evento")
def importa_evento(url_index: str, evento: str, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    try:
        response = http_requests.get(url_index, headers=ROLLERGAMES_HEADERS, timeout=20)
        response.raise_for_status()
        final_links = final_classification_links(response.text, url_index)
        gare_aggiunte = 0
        for item in final_links:
            result_response = http_requests.get(item["url"], headers=ROLLERGAMES_HEADERS, timeout=20)
            result_response.raise_for_status()
            if not parse_final_classification(result_response.text, item["categoria"]):
                continue
            gara = db.query(Gara).filter_by(evento=evento, url=item["url"]).first()
            if gara:
                gara.categoria = item["categoria"]
                gara.moltiplicatore = "1"
            else:
                db.add(Gara(
                    url=item["url"], categoria=item["categoria"],
                    moltiplicatore="1", evento=evento,
                ))
            gare_aggiunte += 1

        evento_catalogo = db.query(EventoCatalogo).filter(EventoCatalogo.nome == evento).first()
        if not evento_catalogo:
            db.add(EventoCatalogo(
                nome=evento,
                url_risultati=verifica_url_risultati(url_index),
            ))
        
        db.commit()
        return {"message": f"Aggiunte {gare_aggiunte} gare per l'evento '{evento}'"}
    except Exception as e:
        return {"message": f"Errore: {str(e)}"}

@app.delete("/admin/reset-completo")
def reset_completo(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    raise HTTPException(status_code=410, detail="Reset globale disattivato; usa le transizioni di competizione per lega")

@app.post("/league/create")
def create_league(req: LeagueCreate, db=Depends(get_db), utente=Depends(get_utente_corrente)):
    if not utente.email_verificata:
        raise HTTPException(status_code=403, detail="Devi avere l'email verificata per creare una lega")
    esistente = db.query(League).filter(League.nome == req.nome).first()
    if esistente:
        raise HTTPException(status_code=400, detail="Nome lega già in uso")
    if req.tipo not in ["privata", "aperta"]:
        raise HTTPException(status_code=400, detail="Tipo lega non valido")
    if req.modalita not in ["listone", "asta"]:
        raise HTTPException(status_code=400, detail="Modalità lega non valida")
    if req.modalita_economica not in ["reset", "continuita"]:
        raise HTTPException(status_code=400, detail="Modalità economica non valida")
    if req.tipo == "privata" and not req.codice:
        raise HTTPException(status_code=400, detail="Le leghe private richiedono un codice")
    if req.atleti_per_categoria < 1:
        raise HTTPException(status_code=400, detail="Atleti per categoria deve essere almeno 1")
    lega = League(
        nome=req.nome,
        codice=req.codice if req.tipo == "privata" else None,
        owner_id=utente.id,
        tipo=req.tipo,
        modalita=req.modalita,
        modalita_economica=req.modalita_economica,
        crediti_iniziali=req.crediti_iniziali,
        atleti_per_categoria=req.atleti_per_categoria,
        mercato_aperto=1,
    )
    db.add(lega)
    db.commit()
    db.refresh(lega)
    evento_attivo = db.query(EventoCatalogo).filter_by(stato="attivo").with_for_update().first()
    if evento_attivo:
        db.add(EventoLega(evento_id=evento_attivo.id, league_id=lega.id, stato="selezionata"))
        db.add(CompetizioneLega(league_id=lega.id, evento_id=evento_attivo.id, numero=1, fase="mercato_aperto"))
    utente.leghe.append(lega)
    db.commit()
    return {"message": f"Lega '{req.nome}' creata! Il mercato è aperto automaticamente. L'evento corrente è gestito dall'admin.", "league_id": lega.id}


def competizione_corrente(db, league_id):
    return db.query(CompetizioneLega).filter(
        CompetizioneLega.league_id == league_id
    ).order_by(CompetizioneLega.numero.desc()).first()


def verifica_gestore_lega(lega, utente):
    if utente.id != lega.owner_id and not utente.is_admin:
        raise HTTPException(status_code=403, detail="Solo il gestore della lega può farlo")


def verifica_url_risultati(url):
    if url is None or not url.strip():
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Il link ai risultati deve iniziare con http:// o https://")
    return url.strip()


def riepilogo_risultati_finali(db, evento_id):
    evento = db.query(EventoCatalogo).filter_by(id=evento_id).first()
    if not evento or not evento.url_risultati:
        expected = []
    else:
        expected = db.query(RisultatoGaraFinale).filter_by(
            evento_id=evento_id, index_url=evento.url_risultati, atteso=True
        ).all()
    ready = [row for row in expected if row.risultati_json]
    athletes_by_category_name = {}
    athletes_by_name = {}
    for athlete in db.query(Athlete).all():
        normalized = normalize_name(athlete.name)
        key = (athlete.categoria, normalized)
        athletes_by_category_name.setdefault(key, []).append(athlete)
        athletes_by_name.setdefault(normalized, []).append(athlete)

    unmatched = {}
    for race in ready:
        try:
            data = json.loads(race.risultati_json)
        except (TypeError, ValueError):
            continue
        for entry in data.get("partecipanti", []):
            if not match_unique_athlete(
                entry.get("nome"), race.categoria, athletes_by_category_name, athletes_by_name
            ):
                unmatched[(race.categoria, entry.get("nome", ""))] = {
                    "categoria": race.categoria, "atleta": entry.get("nome", ""),
                }
    total = len(expected)
    completed = len(ready)
    return {
        "classifiche_totali": total,
        "classifiche_pronte": completed,
        "completo": bool(total) and completed == total,
        "atleti_non_abbinati_count": len(unmatched),
        "atleti_non_abbinati": list(unmatched.values())[:25],
    }


@app.get("/eventi/catalogo")
def eventi_catalogo(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    evento = db.query(EventoCatalogo).filter_by(stato="attivo").first()
    if not evento:
        return []
    return [{"id": evento.id, "nome": evento.nome,
             "descrizione": evento.descrizione,
             "data_evento": evento.data_evento,
             "url_risultati": evento.url_risultati}]


@app.get("/admin/eventi")
def lista_eventi_catalogo_admin(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    eventi = db.query(EventoCatalogo).order_by(EventoCatalogo.data_evento, EventoCatalogo.nome).all()
    result = []
    for event in eventi:
        associations = db.query(EventoLega).filter(EventoLega.evento_id == event.id).all()
        leagues = []
        for association in associations:
            competition = db.query(CompetizioneLega).filter(
                CompetizioneLega.league_id == association.league_id,
                CompetizioneLega.evento_id == event.id,
            ).order_by(CompetizioneLega.numero.desc()).first()
            leagues.append({
                "league_id": association.league_id,
                "lega": association.lega.nome,
                "modalita_economica": association.lega.modalita_economica,
                "stato": association.stato,
                "competizione_id": competition.id if competition else None,
                "fase": competition.fase if competition else None,
            })
        competitions_exist = bool(db.query(CompetizioneLega.id).filter_by(evento_id=event.id).first())
        results_status = riepilogo_risultati_finali(db, event.id)
        result.append({"id": event.id, "nome": event.nome, "descrizione": event.descrizione,
                       "data_evento": event.data_evento, "url_risultati": event.url_risultati,
                       "stato": event.stato, "leghe_associate": leagues,
                       "risultati_live": results_status,
                       "avviabile_globalmente": bool(leagues) and all(item["fase"] == "mercato_chiuso" for item in leagues),
                       "utilizzato": competitions_exist,
                       "modificabile": event.stato != "archiviato",
                       "archiviabile": not db.query(CompetizioneLega.id).filter(
                           CompetizioneLega.evento_id == event.id,
                           CompetizioneLega.fase != "finalizzato",
                       ).first()})
    return result


@app.post("/admin/eventi/{evento_id}/attiva-globale")
def attiva_evento_globale(evento_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    try:
        eventi = db.query(EventoCatalogo).order_by(EventoCatalogo.id).with_for_update().all()
        evento = next((item for item in eventi if item.id == evento_id), None)
        if not evento or evento.stato == "archiviato":
            raise HTTPException(status_code=404, detail="Evento disponibile non trovato")
        evento_corrente = next((item for item in eventi if item.stato == "attivo"), None)
        if evento_corrente and evento_corrente.id != evento.id:
            raise HTTPException(status_code=409, detail=f"Concludi o rimuovi prima l'evento corrente '{evento_corrente.nome}'")
        leghe = db.query(League).order_by(League.id).with_for_update().all()
        preparazione = []
        for lega in leghe:
            precedente = competizione_corrente(db, lega.id)
            if precedente and precedente.evento_id == evento.id:
                if precedente.fase == "finalizzato":
                    raise HTTPException(status_code=409, detail=f"La lega '{lega.nome}' ha già concluso questo evento")
                association = db.query(EventoLega).filter_by(
                    evento_id=evento.id, league_id=lega.id
                ).with_for_update().first()
                preparazione.append((lega, precedente, association, False))
                continue
            if precedente and precedente.fase != "finalizzato":
                raise HTTPException(status_code=409, detail=f"La lega '{lega.nome}' deve concludere '{precedente.evento.nome}' prima di cambiare evento")
            if precedente and lega.mercato_aperto:
                raise HTTPException(status_code=409, detail=f"Chiudi il mercato della lega '{lega.nome}' prima di cambiare evento")
            association = db.query(EventoLega).filter_by(evento_id=evento.id, league_id=lega.id).with_for_update().first()
            if association and association.stato == "completato":
                raise HTTPException(status_code=409, detail=f"La lega '{lega.nome}' ha già partecipato a questo evento")
            numero = precedente.numero + 1 if precedente else 1
            fase = "transizione_in_attesa" if precedente else ("mercato_aperto" if lega.mercato_aperto else "configurata")
            nuova = CompetizioneLega(league_id=lega.id, evento_id=evento.id, numero=numero, fase=fase)
            preparazione.append((lega, nuova, association, True))
        for lega, competizione, association, nuova_competizione in preparazione:
            if association is None:
                association = EventoLega(evento_id=evento.id, league_id=lega.id, stato="selezionata")
                db.add(association)
            else:
                association.stato = "selezionata"
            if nuova_competizione:
                db.add(competizione)
        evento.stato = "attivo"
        db.commit()
        programma_controllo_risultati(evento)
    except Exception:
        db.rollback()
        raise
    return {"evento_id": evento.id, "nome": evento.nome, "leghe_preparate": len(preparazione),
            "transizioni_da_autorizzare": sum(1 for _, comp, _, _ in preparazione if comp.fase == "transizione_in_attesa")}


@app.post("/admin/eventi/{evento_id}/avvia-globale")
def avvia_evento_globale(evento_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    evento = db.query(EventoCatalogo).filter_by(id=evento_id, stato="attivo").with_for_update().first()
    if not evento:
        raise HTTPException(status_code=404, detail="Evento globale non attivo")
    leghe = db.query(League).order_by(League.id).with_for_update().all()
    competizioni = [competizione_corrente(db, lega.id) for lega in leghe]
    non_pronte = [(lega.nome, comp.fase if comp else "senza competizione")
                  for lega, comp in zip(leghe, competizioni)
                  if not comp or comp.evento_id != evento.id or comp.fase != "mercato_chiuso"]
    if non_pronte:
        dettaglio = "; ".join(f"{nome}: {fase.replace('_', ' ')}" for nome, fase in non_pronte[:8])
        raise HTTPException(status_code=409, detail=f"Tutti i mercati devono essere chiusi per avviare l'evento. {dettaglio}")
    try:
        for lega, comp in zip(leghe, competizioni):
            comp.fase = "in_corso"
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"evento_id": evento.id, "fase": "in_corso", "leghe_avviate": len(leghe)}


@app.post("/admin/eventi/{evento_id}/rimuovi-globale")
def rimuovi_evento_globale(evento_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    evento = db.query(EventoCatalogo).filter_by(id=evento_id, stato="attivo").with_for_update().first()
    if not evento:
        raise HTTPException(status_code=404, detail="Evento globale non attivo")
    incompleti = db.query(CompetizioneLega).filter(
        CompetizioneLega.evento_id == evento.id, CompetizioneLega.fase != "finalizzato"
    ).first()
    if incompleti:
        raise HTTPException(status_code=409, detail="Concludi tutte le competizioni prima di rimuovere l'evento corrente")
    evento.stato = "disponibile"
    db.commit()
    programma_controllo_risultati(evento)
    return {"evento_id": evento.id, "stato": evento.stato}


@app.get("/admin/leghe")
def lista_leghe_admin(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    leghe = db.query(League).order_by(League.nome).all()
    return [{"id": league.id, "nome": league.nome, "modalita": league.modalita,
             "modalita_economica": league.modalita_economica,
             "partecipanti": len(league.membri)} for league in leghe]


@app.post("/admin/eventi/{evento_id}/associa-leghe")
def associa_evento_leghe(evento_id: int, req: AssociaEventoLegheRequest,
                         utente=Depends(get_utente_corrente), db=Depends(get_db)):
    raise HTTPException(status_code=410, detail="Gli eventi si attivano globalmente per tutte le leghe")


@app.post("/admin/eventi")
def crea_evento_catalogo(req: EventoCatalogoCreate, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    nome = req.nome.strip()
    if not nome:
        raise HTTPException(status_code=400, detail="Il nome dell'evento è obbligatorio")
    if db.query(EventoCatalogo).filter(EventoCatalogo.nome == nome).first():
        raise HTTPException(status_code=409, detail="Esiste già un evento con questo nome")
    evento = EventoCatalogo(nome=nome, descrizione=req.descrizione,
                            data_evento=req.data_evento, url_risultati=verifica_url_risultati(req.url_risultati))
    db.add(evento)
    db.commit()
    db.refresh(evento)
    return {"id": evento.id, "nome": evento.nome, "stato": evento.stato}


@app.put("/admin/eventi/{evento_id}")
def modifica_evento_catalogo(evento_id: int, req: EventoCatalogoCreate, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    evento = db.query(EventoCatalogo).filter(EventoCatalogo.id == evento_id).first()
    if not evento:
        raise HTTPException(status_code=404, detail="Evento non trovato")
    if evento.stato == "archiviato":
        raise HTTPException(status_code=409, detail="Un evento archiviato non può essere rinominato")
    nome = req.nome.strip()
    if not nome:
        raise HTTPException(status_code=400, detail="Il nome dell'evento è obbligatorio")
    duplicato = db.query(EventoCatalogo).filter(EventoCatalogo.nome == nome, EventoCatalogo.id != evento_id).first()
    if duplicato:
        raise HTTPException(status_code=409, detail="Esiste già un evento con questo nome")
    nome_precedente = evento.nome
    utilizzato = db.query(CompetizioneLega.id).filter_by(evento_id=evento_id).first()
    evento.nome = nome
    if nome != nome_precedente:
        db.query(PuntiEvento).filter(PuntiEvento.evento == nome_precedente).update(
            {PuntiEvento.evento: nome}, synchronize_session=False
        )
        db.query(Gara).filter(Gara.evento == nome_precedente).update(
            {Gara.evento: nome}, synchronize_session=False
        )
    if utilizzato:
        evento.data_evento = req.data_evento
        # The official result index may be added when the competition begins.
        evento.url_risultati = verifica_url_risultati(req.url_risultati)
    else:
        evento.descrizione = req.descrizione
        evento.data_evento = req.data_evento
        evento.url_risultati = verifica_url_risultati(req.url_risultati)
    db.commit()
    programma_controllo_risultati(evento)
    return {"message": "Evento aggiornato", "id": evento.id, "nome": evento.nome}


@app.post("/admin/eventi/{evento_id}/archivia")
def archivia_evento_catalogo(evento_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    evento = db.query(EventoCatalogo).filter(EventoCatalogo.id == evento_id).first()
    if not evento:
        raise HTTPException(status_code=404, detail="Evento non trovato")
    if evento.stato == "attivo":
        raise HTTPException(status_code=409, detail="Rimuovi prima l'evento corrente")
    if db.query(CompetizioneLega.id).filter(
        CompetizioneLega.evento_id == evento_id,
        CompetizioneLega.fase != "finalizzato",
    ).first():
        raise HTTPException(status_code=409, detail="Concludi o finalizza le competizioni associate prima di archiviare l'evento")
    evento.stato = "archiviato"
    db.commit()
    return {"message": "Evento archiviato"}


@app.post("/league/competizione/seleziona")
def seleziona_evento_lega(req: SelezionaEventoRequest, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    raise HTTPException(status_code=410, detail="L'evento è gestito globalmente dall'admin")


@app.post("/admin/competizioni/{competizione_id}/autorizza-transizione")
def autorizza_transizione_competizione(competizione_id: int,
                                       utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    comp = db.query(CompetizioneLega).filter_by(id=competizione_id).with_for_update().first()
    if not comp:
        raise HTTPException(status_code=404, detail="Competizione non trovata")
    lega = db.query(League).filter_by(id=comp.league_id).with_for_update().first()
    if comp.fase != "transizione_in_attesa":
        raise HTTPException(status_code=409, detail="La competizione non è in attesa di transizione")
    precedente = db.query(CompetizioneLega).filter(
        CompetizioneLega.league_id == lega.id,
        CompetizioneLega.numero < comp.numero,
    ).order_by(CompetizioneLega.numero.desc()).with_for_update().first()
    if not precedente or precedente.fase != "finalizzato":
        raise HTTPException(status_code=409, detail="La competizione precedente non è finalizzata")
    try:
        if lega.modalita_economica == "reset":
            for squadra in db.query(Squadra).filter_by(league_id=lega.id).with_for_update().all():
                squadra.atleti.clear()
                squadra.budget = lega.crediti_iniziali
        comp.fase = "configurata"
        lega.mercato_aperto = 0
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"competizione_id": comp.id, "fase": comp.fase,
            "modalita_economica": lega.modalita_economica,
            "reset_eseguito": lega.modalita_economica == "reset"}


@app.get("/league/competizione")
def stato_competizione_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    comp = competizione_corrente(db, lega.id)
    if not comp:
        return None
    return {"id": comp.id, "numero": comp.numero, "fase": comp.fase,
            "evento": comp.evento.nome, "data_evento": comp.evento.data_evento,
            "url_risultati": comp.evento.url_risultati,
            "modalita_economica": lega.modalita_economica}


@app.post("/league/competizione/avanza")
def avanza_competizione_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Solo l'admin globale può avviare l'evento o segnare i risultati")
    lega = db.query(League).filter(League.id == league_id).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    comp = competizione_corrente(db, lega.id)
    if not comp:
        raise HTTPException(status_code=409, detail="Scegli prima un evento")
    next_stage = {
        "in_corso": "risultati_inseriti",
    }
    if comp.fase == "mercato_chiuso":
        raise HTTPException(status_code=409, detail="L'avvio dell'evento è gestito globalmente dall'admin")
    destination = next_stage.get(comp.fase)
    if not destination:
        raise HTTPException(status_code=409, detail="La competizione non è pronta per la transizione successiva")
    comp.fase = destination
    db.commit()
    programma_controllo_risultati(comp.evento)
    return {"competizione_id": comp.id, "fase": comp.fase}


@app.post("/admin/competizioni/{competizione_id}/calcola-punti")
def calcola_punti_competizione(competizione_id: int,
                               utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    comp = db.query(CompetizioneLega).filter_by(id=competizione_id).with_for_update().first()
    if not comp:
        raise HTTPException(status_code=404, detail="Competizione non trovata")
    if comp.fase == "finalizzato":
        raise HTTPException(status_code=409, detail="I risultati finalizzati sono immutabili")
    if comp.fase not in {"risultati_inseriti", "punteggi_calcolati"}:
        raise HTTPException(status_code=409, detail="La competizione non è pronta per il calcolo dei punti")
    if comp.evento.url_risultati:
        try:
            aggiorna_risultati_finali_evento(db, comp.evento)
        except Exception:
            logger.exception("Aggiornamento classifiche fallito prima del calcolo competizione %s", comp.id)
            raise HTTPException(status_code=503, detail="Non riesco a verificare ora le classifiche RollerGames; riprova tra poco")
        live_status = riepilogo_risultati_finali(db, comp.evento_id)
        if not live_status["classifiche_totali"] or not live_status["completo"]:
            raise HTTPException(
                status_code=409,
                detail=("Classifiche finali ancora in aggiornamento: "
                        f"{live_status['classifiche_pronte']}/{live_status['classifiche_totali']} disponibili"),
            )
    rows = db.query(PuntiEvento).filter(PuntiEvento.evento == comp.evento.nome).all()
    if not rows:
        raise HTTPException(status_code=409, detail="Non risultano punti importati per questo evento")
    try:
        db.query(PuntiCompetizione).filter_by(competizione_id=comp.id).delete(synchronize_session=False)
        db.add_all(PuntiCompetizione(competizione_id=comp.id, atleta_id=row.atleta_id, punti=row.punti)
                   for row in rows)
        comp.fase = "punteggi_calcolati"
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"competizione_id": comp.id, "fase": comp.fase, "atleti_con_punti": len(rows)}


@app.get("/admin/competizioni/{competizione_id}/anteprima")
def anteprima_punteggi_competizione(competizione_id: int,
                                    utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    comp = db.query(CompetizioneLega).filter_by(id=competizione_id).first()
    if not comp:
        raise HTTPException(status_code=404, detail="Competizione non trovata")
    points = {row.atleta_id: row.punti for row in db.query(PuntiCompetizione).filter_by(
        competizione_id=comp.id
    ).all()}
    rows = db.query(RosaCompetizione).filter_by(competizione_id=comp.id).order_by(
        RosaCompetizione.squadra_id, RosaCompetizione.atleta_nome
    ).all()
    by_team = {}
    for row in rows:
        team = db.query(Squadra).filter_by(id=row.squadra_id).first()
        owner = db.query(User).filter_by(id=team.user_id).first() if team else None
        entry = by_team.setdefault(row.squadra_id, {
            "squadra_id": row.squadra_id, "squadra": row.squadra_nome,
            "username": owner.username if owner else "?", "punti": 0, "atleti": [],
        })
        awarded = points.get(row.atleta_id, 0)
        entry["atleti"].append({"atleta_id": row.atleta_id, "atleta": row.atleta_nome,
                                "categoria": row.categoria, "punti": awarded})
        entry["punti"] += awarded
    return {"competizione_id": comp.id, "evento": comp.evento.nome, "fase": comp.fase,
            "finalizzata": comp.fase == "finalizzato",
            "partecipanti": sorted(by_team.values(), key=lambda item: (-item["punti"], item["username"]))}


@app.post("/admin/competizioni/{competizione_id}/finalizza")
def finalizza_competizione(competizione_id: int, conferma: bool = False,
                           utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    comp = db.query(CompetizioneLega).filter_by(id=competizione_id).with_for_update().first()
    if not comp:
        raise HTTPException(status_code=404, detail="Competizione non trovata")
    if comp.fase == "finalizzato":
        preview = anteprima_punteggi_competizione(competizione_id, utente=utente, db=db)
        return {"competizione_id": comp.id, "fase": comp.fase, "gia_finalizzata": True,
                "partecipanti": preview["partecipanti"]}
    if not conferma:
        raise HTTPException(status_code=409, detail="Conferma esplicitamente di avere verificato l'anteprima dei risultati")
    if comp.fase != "punteggi_calcolati":
        raise HTTPException(status_code=409, detail="Calcola e verifica i punteggi prima della finalizzazione")
    if comp.evento.url_risultati:
        try:
            aggiorna_risultati_finali_evento(db, comp.evento)
        except Exception:
            logger.exception("Aggiornamento classifiche fallito prima della finalizzazione competizione %s", comp.id)
            raise HTTPException(status_code=503, detail="Non riesco a verificare ora le classifiche RollerGames; riprova tra poco")
        live_status = riepilogo_risultati_finali(db, comp.evento_id)
        if not live_status["classifiche_totali"] or not live_status["completo"]:
            raise HTTPException(
                status_code=409,
                detail=("Classifiche finali ancora in aggiornamento: "
                        f"{live_status['classifiche_pronte']}/{live_status['classifiche_totali']} disponibili"),
            )
    source_points = db.query(PuntiCompetizione).filter_by(competizione_id=comp.id).all()
    if not source_points:
        raise HTTPException(status_code=409, detail="Non risultano punti calcolati per questa competizione")
    points = {row.atleta_id: row.punti for row in source_points}
    roster = db.query(RosaCompetizione).filter_by(competizione_id=comp.id).all()
    try:
        per_squadra = {}
        for row in roster:
            squadra = db.query(Squadra).filter_by(id=row.squadra_id).first()
            utente_squadra = db.query(User).filter_by(id=squadra.user_id).first() if squadra else None
            if not squadra or not utente_squadra:
                raise HTTPException(status_code=409, detail="La rosa storica contiene una squadra o un partecipante mancante")
            db.add(RisultatoPartecipante(
                league_id=comp.league_id, competizione_id=comp.id,
                squadra_id=row.squadra_id, user_id=squadra.user_id,
                atleta_id=row.atleta_id, squadra_nome=row.squadra_nome,
                username=utente_squadra.username, atleta_nome=row.atleta_nome,
                punti=points.get(row.atleta_id, 0),
            ))
            tally = per_squadra.setdefault(row.squadra_id, {"punti": 0, "numero": 0})
            tally["punti"] += points.get(row.atleta_id, 0)
            tally["numero"] += 1
        for squadra in db.query(Squadra).filter_by(league_id=comp.league_id).all():
            owner = db.query(User).filter_by(id=squadra.user_id).first()
            if not owner:
                raise HTTPException(status_code=409, detail="Una squadra della lega non ha un partecipante valido")
            tally = per_squadra.get(squadra.id, {"punti": 0, "numero": 0})
            bonus = squadra.punti_bonus or 0
            db.add(ClassificaCompetizione(
                league_id=comp.league_id, competizione_id=comp.id,
                squadra_id=squadra.id, user_id=owner.id, squadra_nome=squadra.nome,
                username=owner.username, numero_atleti=tally["numero"],
                punti_atleti=tally["punti"], punti_bonus=bonus,
                punti_totali=tally["punti"] + bonus,
            ))
        comp.fase = "finalizzato"
        comp.finalizzato_da = utente.id
        comp.finalizzato_il = datetime.now(timezone.utc)
        lega = db.query(League).filter_by(id=comp.league_id).with_for_update().first()
        if lega:
            lega.mercato_aperto = 0
        association = db.query(EventoLega).filter_by(
            evento_id=comp.evento_id, league_id=comp.league_id
        ).first()
        if association:
            association.stato = "completato"
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"competizione_id": comp.id, "fase": comp.fase,
            "finalizzato_da": utente.username, "finalizzato_il": comp.finalizzato_il.isoformat(),
            "partecipanti": anteprima_punteggi_competizione(competizione_id, utente=utente, db=db)["partecipanti"]}


@app.post("/admin/competizioni/{competizione_id}/correggi-risultati")
def correggi_risultati_finalizzati(competizione_id: int, req: CorrezioneRisultatoRequest,
                                   utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    comp = db.query(CompetizioneLega).filter_by(id=competizione_id).with_for_update().first()
    if not comp:
        raise HTTPException(status_code=404, detail="Competizione non trovata")
    if comp.fase != "finalizzato":
        raise HTTPException(status_code=409, detail="Si possono correggere soltanto risultati finalizzati")
    reason = req.motivazione.strip()
    if not reason or not req.risultati:
        raise HTTPException(status_code=400, detail="Inserisci una motivazione e almeno un risultato da correggere")
    athlete_ids = [row.atleta_id for row in req.risultati]
    if len(set(athlete_ids)) != len(athlete_ids):
        raise HTTPException(status_code=400, detail="Atleta ripetuto nella stessa richiesta di correzione")
    try:
        for change in req.risultati:
            source = db.query(PuntiCompetizione).filter_by(
                competizione_id=comp.id, atleta_id=change.atleta_id
            ).with_for_update().first()
            if not source:
                raise HTTPException(status_code=404, detail=f"Punteggio non trovato per atleta {change.atleta_id}")
            old_points = source.punti
            official_rows = db.query(RisultatoPartecipante).filter_by(
                competizione_id=comp.id, atleta_id=change.atleta_id
            ).with_for_update().all()
            if not official_rows:
                raise HTTPException(status_code=409, detail=f"Nessun partecipante possiede l'atleta {change.atleta_id} nella rosa storica")
            source.punti = change.punti
            for official in official_rows:
                db.add(CorrezioneRisultato(
                    competizione_id=comp.id, squadra_id=official.squadra_id,
                    atleta_id=change.atleta_id, punti_precedenti=official.punti,
                    punti_nuovi=change.punti, autore_id=utente.id, motivazione=reason,
                ))
                frozen_standing = db.query(ClassificaCompetizione).filter_by(
                    competizione_id=comp.id, squadra_id=official.squadra_id
                ).with_for_update().first()
                if frozen_standing:
                    difference = change.punti - official.punti
                    frozen_standing.punti_atleti += difference
                    frozen_standing.punti_totali += difference
                official.punti = change.punti
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"competizione_id": comp.id, "correzioni_registrate": len(req.risultati),
            "partecipanti": anteprima_punteggi_competizione(competizione_id, utente=utente, db=db)["partecipanti"]}

@app.post("/league/join")
def join_league(codice: str = None, league_id: int = None, db=Depends(get_db), utente=Depends(get_utente_corrente)):
    lega = None
    if league_id is not None:
        lega = db.query(League).filter(League.id == league_id, League.tipo == "aperta").with_for_update().first()
    if not lega and codice:
        lega = db.query(League).filter(League.codice == codice).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Codice non valido")
    comp = competizione_corrente(db, lega.id)
    if comp and comp.fase in {"mercato_chiuso", "in_corso", "risultati_inseriti", "punteggi_calcolati"}:
        raise HTTPException(status_code=409, detail="Non è possibile unirsi durante una competizione bloccata")
    if lega in utente.leghe:
        raise HTTPException(status_code=400, detail="Sei già in questa lega")
    utente.leghe.append(lega)
    db.commit()
    return {"message": f"Sei entrato nella lega '{lega.nome}'!", "league_id": lega.id}

@app.get("/league/mie-leghe")
def mie_leghe(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    return [{
        "id": l.id,
        "nome": l.nome,
        "tipo": l.tipo,
        "modalita": l.modalita,
        "modalita_economica": l.modalita_economica,
        "is_owner": l.owner_id == utente.id
    } for l in utente.leghe]

# Migrazione leghe non più necessaria: il nuovo schema viene creato direttamente dai models.

@app.get("/league/dettagli")
def dettagli_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")

    partecipanti = []
    for m in lega.membri:
        squadra = db.query(Squadra).filter(Squadra.user_id == m.id, Squadra.league_id == league_id).first()
        partecipanti.append({
            "username": m.username,
            "squadra": squadra.nome if squadra else None,
            "n_atleti": len(squadra.atleti) if squadra else 0,
            "is_owner": m.id == lega.owner_id
        })

    return {
        "id": lega.id,
        "nome": lega.nome,
        "tipo": lega.tipo,
        "modalita": lega.modalita,
        "modalita_economica": lega.modalita_economica,
        "mercato_aperto": bool(lega.mercato_aperto),
        "codice": lega.codice if utente.id == lega.owner_id else None,
        "owner": db.query(User).filter(User.id == lega.owner_id).first().username,
        "gestore": utente.id == lega.owner_id or bool(utente.is_admin),
        "partecipanti": partecipanti
    }


@app.get("/league/classifica")
def classifica_lega(league_id: int, evento: str = None, competizione_id: int = None,
                    generale: bool = False, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    if generale:
        if lega.modalita_economica != "continuita":
            raise HTTPException(status_code=400, detail="La classifica generale è disponibile solo per le leghe in continuità")
        snapshots = db.query(ClassificaCompetizione).join(
            CompetizioneLega, CompetizioneLega.id == ClassificaCompetizione.competizione_id
        ).filter(
            ClassificaCompetizione.league_id == league_id,
            CompetizioneLega.fase == "finalizzato",
            ClassificaCompetizione.numero_atleti >= lega.atleti_per_categoria * 8,
        ).order_by(CompetizioneLega.numero).all()
        totals = {}
        for snapshot in snapshots:
            entry = totals.setdefault(snapshot.user_id, {
                "username": snapshot.username, "squadra": snapshot.squadra_nome,
                "punti": 0, "n_atleti": snapshot.numero_atleti,
                "is_new": 0, "eventi_finalizzati": 0,
            })
            entry["punti"] += snapshot.punti_totali
            entry["squadra"] = snapshot.squadra_nome
            entry["n_atleti"] = snapshot.numero_atleti
            entry["eventi_finalizzati"] += 1
        results = list(totals.values())
        results.sort(key=lambda row: (-row["punti"], row["username"].casefold()))
        return results
    squadre_lega = db.query(Squadra).filter(Squadra.league_id == league_id).all()
    competizione = db.query(CompetizioneLega).filter(
        CompetizioneLega.id == competizione_id,
        CompetizioneLega.league_id == league_id,
    ).first() if competizione_id else competizione_corrente(db, league_id)
    if competizione_id and not competizione:
        raise HTTPException(status_code=404, detail="Competizione non trovata in questa lega")
    risultati = []
    for squadra in squadre_lega:
        snapshot_ids = []
        if competizione:
            if competizione.fase == "finalizzato":
                standing = db.query(ClassificaCompetizione).filter_by(
                    competizione_id=competizione.id, squadra_id=squadra.id
                ).first()
                if not standing or standing.numero_atleti < lega.atleti_per_categoria * 8:
                    continue
                risultati.append({
                    "username": standing.username, "squadra": standing.squadra_nome,
                    "punti": standing.punti_totali, "n_atleti": standing.numero_atleti,
                    "is_new": squadra.is_new or 0,
                })
                continue
            snapshot_ids = [row[0] for row in db.query(RosaCompetizione.atleta_id).filter(
                    RosaCompetizione.competizione_id == competizione.id,
                    RosaCompetizione.squadra_id == squadra.id,
                ).all()]
            nome_snapshot = db.query(RosaCompetizione.squadra_nome).filter(
                RosaCompetizione.competizione_id == competizione.id,
                RosaCompetizione.squadra_id == squadra.id,
            ).first()
            if len(snapshot_ids) >= lega.atleti_per_categoria * 8:
                punti_totali = sum(
                    riga.punti for riga in db.query(PuntiCompetizione).filter(
                        PuntiCompetizione.competizione_id == competizione.id,
                        PuntiCompetizione.atleta_id.in_(snapshot_ids),
                    ).all()
                ) if snapshot_ids else 0
            else:
                continue
        elif len(squadra.atleti) >= lega.atleti_per_categoria * 8:
            if evento:
                punti_totali = 0
                for atleta in squadra.atleti:
                    pe = db.query(PuntiEvento).filter(
                        PuntiEvento.atleta_id == atleta.id,
                        PuntiEvento.evento == evento
                    ).first()
                    if pe:
                        punti_totali += pe.punti
            else:
                punti_totali = sum(a.punti for a in squadra.atleti)
        else:
            continue
        punti_totali += squadra.punti_bonus or 0
        u = db.query(User).filter(User.id == squadra.user_id).first()
        risultati.append({
            "username": u.username if u else "?",
            "squadra": nome_snapshot[0] if competizione and nome_snapshot else squadra.nome,
            "punti": punti_totali,
            "n_atleti": len(snapshot_ids) if competizione else len(squadra.atleti),
            "is_new": squadra.is_new or 0
        })
    risultati.sort(key=lambda x: x["punti"], reverse=True)
    return risultati


@app.get("/league/competizioni")
def lista_competizioni_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    competizioni = db.query(CompetizioneLega).filter(
        CompetizioneLega.league_id == lega.id
    ).order_by(CompetizioneLega.numero.desc()).all()
    return [{"id": c.id, "numero": c.numero, "evento": c.evento.nome,
             "fase": c.fase, "finalizzato_il": c.finalizzato_il.isoformat() if c.finalizzato_il else None,
             "finalizzato_da": db.query(User.username).filter(User.id == c.finalizzato_da).scalar() if c.finalizzato_da else None}
            for c in competizioni]

# Migrazione utente-leghe non più necessaria: il nuovo schema viene creato direttamente dai models.

@app.get("/gare/eventi")
def gare_eventi(db=Depends(get_db)):
    eventi = db.query(PuntiEvento.evento).distinct().all()
    return [e[0] for e in eventi]

@app.get("/gare/risultati")
def gare_risultati(evento: str, league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    # Prendi atleti della squadra dell'utente in questa lega
    squadra = db.query(Squadra).filter(Squadra.user_id == utente.id, Squadra.league_id == league_id).first()
    atleti_squadra = [a.id for a in squadra.atleti] if squadra else []
    
    # Prendi tutti i risultati dell'evento
    risultati = db.query(PuntiEvento).filter(PuntiEvento.evento == evento).all()
    
    # Raggruppa per categoria
    categorie = {}
    for r in risultati:
        atleta = db.query(Athlete).filter(Athlete.id == r.atleta_id).first()
        if not atleta:
            continue
        cat = r.categoria
        if cat not in categorie:
            categorie[cat] = []
        categorie[cat].append({
            "id": atleta.id,
            "name": atleta.name,
            "punti": r.punti,
            "in_squadra": atleta.id in atleti_squadra
        })
    
    # Ordina ogni categoria per punti
    for cat in categorie:
        categorie[cat].sort(key=lambda x: x["punti"], reverse=True)
    
    return categorie

# Migrazione visibilità atleti non più necessaria: il nuovo schema viene creato direttamente dai models.

@app.post("/admin/atleta-visibilita/{atleta_id}")
def cambia_visibilita(atleta_id: int, visibile: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
    if not atleta:
        raise HTTPException(status_code=404, detail="Atleta non trovato")
    atleta.visibile = visibile
    db.commit()
    return {"message": f"{atleta.name} {'visibile' if visibile else 'nascosto'}"}

@app.post("/admin/nascondi-tutti")
def nascondi_tutti(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    db.query(Athlete).update({"visibile": 0})
    db.commit()
    return {"message": "Tutti gli atleti nascosti"}

@app.post("/admin/mostra-tutti")
def mostra_tutti(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    db.query(Athlete).update({"visibile": 1})
    db.commit()
    return {"message": "Tutti gli atleti visibili"}

@app.get("/admin/atleti-tutti")
def atleti_tutti(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    atleti = db.query(Athlete).all()
    return atleti
    

@app.post("/admin/reset-totale")
def reset_totale(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    raise HTTPException(status_code=410, detail="Reset globale disattivato; usa le transizioni di competizione per lega")

@app.post("/squadra/rinomina")
def rinomina_squadra(nome: str, league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    squadra = db.query(Squadra).filter(Squadra.user_id == utente.id, Squadra.league_id == league_id).first()
    if not squadra:
        raise HTTPException(status_code=404, detail="Nessuna squadra trovata")
    squadra.nome = nome
    db.commit()
    return {"message": f"Squadra rinominata in '{nome}'"}


@app.get("/admin/statistiche")
def statistiche(league_id: int = None, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")

    totale_utenti = db.query(User).count()

    query_squadre = db.query(Squadra)
    if league_id:
        query_squadre = query_squadre.filter(Squadra.league_id == league_id)
    squadre = query_squadre.all()

    squadre_complete = sum(1 for s in squadre if len(s.atleti) == 16)

    lista = []
    for s in squadre:
        u = db.query(User).filter(User.id == s.user_id).first()
        lista.append({
            "username": u.username if u else "?",
            "league_id": s.league_id,
            "nome_squadra": s.nome,
            "n_atleti": len(s.atleti),
            "completa": len(s.atleti) == 16
        })

    return {
        "utenti_registrati": totale_utenti,
        "squadre_totali": len(squadre),
        "squadre_complete": squadre_complete,
        "lista": lista
    }

@app.get("/admin/utenti")
def lista_utenti_admin(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    utenti = db.query(User).order_by(User.username.asc()).all()
    return [{"username": account.username, "email": account.email} for account in utenti]

@app.delete("/admin/elimina-utente/{username}")
def elimina_utente(username: str, utente_corrente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente_corrente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    utente = db.query(User).filter(User.username == username).first()
    if not utente:
        raise HTTPException(status_code=404, detail="Utente non trovato")
    squadre = db.query(Squadra).filter(Squadra.user_id == utente.id).all()
    for squadra in squadre:
        db.execute(text(f"DELETE FROM squadra_atleti WHERE squadra_id = {squadra.id}"))
        db.delete(squadra)
    db.delete(utente)
    db.commit()
    return {"message": f"Utente '{username}' eliminato"}

@app.get("/league/tutte")
def tutte_le_leghe(db=Depends(get_db)):
    leghe = db.query(League).filter(League.tipo == "aperta").all()
    return [{
        "id": l.id,
        "nome": l.nome,
        "modalita": l.modalita,
        "membri": len(l.membri)
    } for l in leghe]


@app.delete("/admin/elimina-atleta/{atleta_id}")
def elimina_atleta(atleta_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    db.execute(text(f"DELETE FROM squadra_atleti WHERE atleta_id = {atleta_id}"))
    db.execute(text(f"DELETE FROM punti_evento WHERE atleta_id = {atleta_id}"))
    db.commit()
    atleta = db.query(Athlete).filter(Athlete.id == atleta_id).first()
    if not atleta:
        raise HTTPException(status_code=404, detail="Atleta non trovato")
    db.delete(atleta)
    db.commit()
    return {"message": f"{atleta.name} eliminato"}

@app.get("/atleti/piu-acquistati")
def atleti_piu_acquistati(db=Depends(get_db)):
    from sqlalchemy import text
    risultati = db.execute(text("""
        SELECT a.id, a.name, a.categoria, a.prezzo, COUNT(sa.atleta_id) as count
        FROM athletes a
        LEFT JOIN squadra_atleti sa ON a.id = sa.atleta_id
        WHERE a.visibile = 1
        GROUP BY a.id, a.name, a.categoria, a.prezzo
        ORDER BY count DESC
        LIMIT 10
    """)).fetchall()
    return [{"id": r[0], "name": r[1], "categoria": r[2], "prezzo": r[3], "in_squadre": r[4]} for r in risultati]

@app.post("/league/messaggio")
def invia_messaggio(testo: str, league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    if len(testo.strip()) == 0:
        raise HTTPException(status_code=400, detail="Messaggio vuoto")
    if len(testo) > 300:
        raise HTTPException(status_code=400, detail="Messaggio troppo lungo (max 300 caratteri)")
    msg = Messaggio(testo=testo, user_id=utente.id, league_id=league_id)
    db.add(msg)
    db.commit()
    return {"message": "Messaggio inviato"}

@app.get("/league/messaggi")
def get_messaggi(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    messaggi = db.query(Messaggio).filter(Messaggio.league_id == league_id).order_by(Messaggio.id.desc()).limit(50).all()
    return [{"id": m.id, "testo": m.testo, "username": db.query(User).filter(User.id == m.user_id).first().username} for m in reversed(messaggi)]

@app.post("/admin/fix-utente-vuoto")
def fix_utente_vuoto(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    utente = db.query(User).filter(User.username == "").first()
    if not utente:
        utente = db.query(User).filter(User.username == None).first()
    if not utente:
        return {"message": "Nessun utente vuoto trovato"}
    squadre = db.query(Squadra).filter(Squadra.user_id == utente.id).all()
    for squadra in squadre:
        db.execute(text(f"DELETE FROM squadra_atleti WHERE squadra_id = {squadra.id}"))
        db.delete(squadra)
    db.delete(utente)
    db.commit()
    return {"message": "Utente vuoto eliminato"}

@app.post("/admin/aggiungi-atleta-manuale")
def aggiungi_atleta_manuale(name: str, categoria: str, prezzo: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    nuovo = Athlete(name=name, categoria=categoria, punti=0, prezzo=prezzo, gare=0, malus=0, visibile=1)
    db.add(nuovo)
    db.commit()
    return {"message": f"{name} aggiunto!"}

@app.get("/league/squadre")
def squadre_lega(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    if lega.mercato_aperto:
        raise HTTPException(status_code=403, detail="Il mercato è ancora aperto")
    squadre_db = db.query(Squadra).filter(Squadra.league_id == league_id).all()
    risultato = []
    for squadra in squadre_db:
        if len(squadra.atleti) == 16:
            u = db.query(User).filter(User.id == squadra.user_id).first()
            risultato.append({
                "username": u.username,
                "squadra": squadra.nome,
                "atleti": [{"name": a.name, "categoria": a.categoria, "prezzo": a.prezzo} for a in squadra.atleti]
            })
    return risultato

# Endpoint temporaneo di reset password rimosso prima del deploy pubblico.

@app.get("/league/atleti-squadra")
def atleti_squadra(username: str, league_id: int, evento: str = None, competizione_id: int = None, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    utente_target = db.query(User).filter(User.username == username).first()
    if not utente_target:
        raise HTTPException(status_code=404, detail="Utente non trovato")
    squadra = db.query(Squadra).filter(Squadra.user_id == utente_target.id, Squadra.league_id == league_id).first()
    if not squadra:
        raise HTTPException(status_code=404, detail="Squadra non trovata")
    if competizione_id:
        comp = db.query(CompetizioneLega).filter(
            CompetizioneLega.id == competizione_id,
            CompetizioneLega.league_id == league_id,
        ).first()
        if not comp:
            raise HTTPException(status_code=404, detail="Competizione non trovata")
        if comp.fase == "finalizzato":
            frozen_results = db.query(RisultatoPartecipante).filter(
                RisultatoPartecipante.competizione_id == comp.id,
                RisultatoPartecipante.squadra_id == squadra.id,
            ).order_by(RisultatoPartecipante.punti.desc(), RisultatoPartecipante.atleta_nome).all()
            return [{"id": row.atleta_id, "name": row.atleta_nome,
                     "categoria": db.query(RosaCompetizione.categoria).filter_by(
                         competizione_id=comp.id, squadra_id=squadra.id, atleta_id=row.atleta_id
                     ).scalar() or "", "punti": row.punti} for row in frozen_results]
        snapshot = db.query(RosaCompetizione).filter(
            RosaCompetizione.competizione_id == comp.id,
            RosaCompetizione.squadra_id == squadra.id,
        ).all()
        atleti = [(row.atleta_id, row.atleta_nome, row.categoria) for row in snapshot]
    else:
        comp = None
        atleti = [(a.id, a.name, a.categoria) for a in squadra.atleti]
    risultato = []
    for atleta_id, atleta_nome, categoria in atleti:
        if comp:
            pe = db.query(PuntiCompetizione).filter(
                PuntiCompetizione.atleta_id == atleta_id,
                PuntiCompetizione.competizione_id == comp.id
            ).first()
            punti = pe.punti if pe else 0
        elif evento:
            pe = db.query(PuntiEvento).filter(
                PuntiEvento.atleta_id == atleta_id,
                PuntiEvento.evento == evento
            ).first()
            punti = pe.punti if pe else 0
        else:
            athlete = db.query(Athlete).filter(Athlete.id == atleta_id).first()
            punti = athlete.punti if athlete else 0
        risultato.append({
            "id": atleta_id,
            "name": atleta_nome,
            "categoria": categoria,
            "punti": punti
        })
    risultato.sort(key=lambda x: x["punti"], reverse=True)
    return risultato


@app.get("/league/storico-squadra")
def storico_squadra(username: str, league_id: int,
                    utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter_by(id=league_id).first()
    if not lega or lega not in utente.leghe:
        raise HTTPException(status_code=404, detail="Non sei in questa lega")
    target = db.query(User).filter_by(username=username).first()
    if not target:
        raise HTTPException(status_code=404, detail="Utente non trovato")
    team = db.query(Squadra).filter_by(user_id=target.id, league_id=league_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Squadra non trovata")
    snapshots = db.query(ClassificaCompetizione, CompetizioneLega, EventoCatalogo).join(
        CompetizioneLega, CompetizioneLega.id == ClassificaCompetizione.competizione_id
    ).join(EventoCatalogo, EventoCatalogo.id == CompetizioneLega.evento_id).filter(
        ClassificaCompetizione.squadra_id == team.id,
        ClassificaCompetizione.league_id == league_id,
        CompetizioneLega.fase == "finalizzato",
    ).order_by(CompetizioneLega.numero.desc()).all()
    history = []
    for standing, competition, event in snapshots:
        athletes = db.query(RisultatoPartecipante).filter_by(
            competizione_id=competition.id, squadra_id=team.id
        ).order_by(RisultatoPartecipante.punti.desc(), RisultatoPartecipante.atleta_nome).all()
        history.append({
            "competizione_id": competition.id, "numero": competition.numero,
            "evento": event.nome, "punti": standing.punti_totali,
            "punti_bonus": standing.punti_bonus,
            "finalizzato_il": competition.finalizzato_il.isoformat() if competition.finalizzato_il else None,
            "atleti": [{"id": athlete.atleta_id, "name": athlete.atleta_nome,
                        "punti": athlete.punti} for athlete in athletes],
        })
    return history

@app.get("/admin/debug-squadre")
def debug_squadre(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    from sqlalchemy import text
    totale_squadre = db.execute(text("SELECT COUNT(*) FROM squadre")).scalar()
    atleti_per_squadra = db.execute(text("""
        SELECT squadra_id, COUNT(*) as n
        FROM squadra_atleti
        GROUP BY squadra_id
    """)).fetchall()
    complete = sum(1 for r in atleti_per_squadra if r[1] == 16)
    return {
        "totale_squadre": totale_squadre,
        "squadre_complete": complete,
        "distribuzione": sorted(set(r[1] for r in atleti_per_squadra))
    }

@app.post("/admin/fix-squadre-eccesso")
def fix_squadre_eccesso(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    from sqlalchemy import text
    squadre = db.execute(text("""
        SELECT squadra_id, COUNT(*) as n
        FROM squadra_atleti
        GROUP BY squadra_id
        HAVING COUNT(*) > 16
    """)).fetchall()
    sistemate = 0
    for s in squadre:
        squadra_id = s[0]
        atleti = db.execute(text(f"SELECT atleta_id FROM squadra_atleti WHERE squadra_id = {squadra_id}")).fetchall()
        eccesso = len(atleti) - 16
        # Rimuovi gli ultimi atleti in eccesso
        for i in range(eccesso):
            atleta_id = atleti[-(i+1)][0]
            db.execute(text(f"DELETE FROM squadra_atleti WHERE squadra_id = {squadra_id} AND atleta_id = {atleta_id}"))
        sistemate += 1
    db.commit()
    return {"message": f"{sistemate} squadre sistemate"}



@app.get("/admin/debug-utente/{username}")
def debug_utente(username: str, utente_corrente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente_corrente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    utente = db.query(User).filter(User.username == username).first()
    if not utente:
        raise HTTPException(status_code=404, detail="Utente non trovato")
    squadra = db.query(Squadra).filter(Squadra.user_id == utente.id).first()
    if not squadra:
        raise HTTPException(status_code=404, detail="Squadra non trovata")
    righe = db.execute(text(f"SELECT atleta_id, COUNT(*) as n FROM squadra_atleti WHERE squadra_id = {squadra.id} GROUP BY atleta_id HAVING COUNT(*) > 1")).fetchall()
    tutti = db.execute(text(f"SELECT atleta_id FROM squadra_atleti WHERE squadra_id = {squadra.id}")).fetchall()
    return {
        "squadra_id": squadra.id,
        "totale_righe": len(tutti),
        "duplicati": [{"atleta_id": r[0], "count": r[1]} for r in righe]
    }

@app.post("/admin/fix-duplicato")
def fix_duplicato(squadra_id: int, atleta_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    db.execute(text(f"DELETE FROM squadra_atleti WHERE squadra_id = {squadra_id} AND atleta_id = {atleta_id} AND ctid = (SELECT ctid FROM squadra_atleti WHERE squadra_id = {squadra_id} AND atleta_id = {atleta_id} LIMIT 1)"))
    db.commit()
    return {"message": "Duplicato eliminato"}

@app.get("/admin/debug-tutte-squadre")
def debug_tutte_squadre(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    righe = db.execute(text("""
        SELECT s.id, u.username, s.nome, COUNT(sa.atleta_id) as n_righe
        FROM squadre s
        JOIN users u ON u.id = s.user_id
        JOIN squadra_atleti sa ON sa.squadra_id = s.id
        GROUP BY s.id, u.username, s.nome
        HAVING COUNT(sa.atleta_id) > 16
        ORDER BY n_righe DESC
    """)).fetchall()
    return [{"squadra_id": r[0], "username": r[1], "squadra": r[2], "n_righe": r[3]} for r in righe]

@app.post("/admin/fix-tutti-duplicati")
def fix_tutti_duplicati(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    squadre = db.execute(text("""
        SELECT squadra_id, COUNT(*) as n
        FROM squadra_atleti
        GROUP BY squadra_id
        HAVING COUNT(*) > 16
    """)).fetchall()
    
    sistemate = 0
    for s in squadre:
        squadra_id = s[0]
        # Trova atleti duplicati
        duplicati = db.execute(text(f"""
            SELECT atleta_id, COUNT(*) as n
            FROM squadra_atleti
            WHERE squadra_id = {squadra_id}
            GROUP BY atleta_id
            HAVING COUNT(*) > 1
        """)).fetchall()
        
        for d in duplicati:
            atleta_id = d[0]
            # Elimina una riga duplicata tenendo la prima
            db.execute(text(f"""
                DELETE FROM squadra_atleti
                WHERE ctid IN (
                    SELECT ctid FROM squadra_atleti
                    WHERE squadra_id = {squadra_id} AND atleta_id = {atleta_id}
                    OFFSET 1
                )
            """))
        sistemate += 1
    
    db.commit()
    return {"message": f"{sistemate} squadre sistemate"}

@app.post("/admin/migrazione-prezzo-precedente")
def migrazione_prezzo_precedente(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    try:
        db.execute(text("ALTER TABLE athletes ADD COLUMN prezzo_precedente INTEGER DEFAULT 0"))
        db.commit()
    except:
        pass
    db.execute(text("UPDATE athletes SET prezzo_precedente = prezzo WHERE prezzo_precedente = 0"))
    db.commit()
    return {"message": "Migrazione completata"}

@app.post("/admin/ripristina-prezzi")
def ripristina_prezzi(utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    atleti = db.query(Athlete).filter(
        Athlete.categoria.in_(["Ragazzi Maschi", "Ragazze Femminile"]),
        Athlete.prezzo_precedente > 0
    ).all()
    ripristinati = 0
    for atleta in atleti:
        atleta.prezzo = atleta.prezzo_precedente
        atleta.prezzo_precedente = 0
        ripristinati += 1
    db.commit()
    return {"message": f"Prezzi ripristinati per {ripristinati} atleti"}

@app.get("/atleti/plusvalenze")
def atleti_plusvalenze(db=Depends(get_db)):
    atleti = db.query(Athlete).filter(
        Athlete.prezzo_precedente > 0,
        Athlete.visibile == 1
    ).all()
    risultati = []
    for a in atleti:
        diff = a.prezzo - a.prezzo_precedente
        if diff > 0:
            risultati.append({
                "id": a.id,
                "name": a.name,
                "categoria": a.categoria,
                "prezzo_precedente": a.prezzo_precedente,
                "prezzo": a.prezzo,
                "diff": diff
            })
    risultati.sort(key=lambda x: x["diff"], reverse=True)
    return risultati[:5]

@app.post("/admin/aggiorna-prezzo-atleta")
def aggiorna_prezzo_atleta(req: AggiornaPrezzoRequest, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    atleta = db.query(Athlete).filter(Athlete.id == req.atleta_id).first()
    if not atleta:
        raise HTTPException(status_code=404, detail="Atleta non trovato")
    atleta.prezzo_precedente = atleta.prezzo
    atleta.prezzo = req.nuovo_prezzo
    db.commit()
    return {"message": f"{atleta.name}: {atleta.prezzo_precedente}cr → {req.nuovo_prezzo}cr"}

@app.get("/admin/media-campionato")
def media_campionato(league_id: int, utente=Depends(get_utente_corrente), db=Depends(get_db)):
    if not utente.is_admin:
        raise HTTPException(status_code=403, detail="Non sei admin")
    squadre = db.query(Squadra).filter(Squadra.league_id == league_id).all()
    punti_totali = []
    crediti_ragazzi = []

    for squadra in squadre:
        if len(squadra.atleti) < 16:
            continue

        # Media punti squadra
        punti = sum(
            (db.query(PuntiEvento).filter(
                PuntiEvento.atleta_id == a.id,
                PuntiEvento.evento == "Campionati Italiani Pista 2026"
            ).first() or type('', (), {'punti': 0})()).punti
            for a in squadra.atleti
        )
        punti_totali.append(punti)

        # Crediti spesi su Ragazzi/Ragazze
        speso_ragazzi = sum(
            a.prezzo for a in squadra.atleti
            if a.categoria in ["Ragazzi Maschi", "Ragazze Femminile"]
        )
        crediti_ragazzi.append(speso_ragazzi)

    if not punti_totali:
        return {"media_punti": 0, "media_crediti_ragazzi": 0, "squadre_complete": 0}

    return {
        "media_punti": round(sum(punti_totali) / len(punti_totali)),
        "media_crediti_ragazzi": round(sum(crediti_ragazzi) / len(crediti_ragazzi)),
        "squadre_complete": len(punti_totali)
    }


# Migrazione gara punti non più necessaria: il nuovo schema viene creato direttamente dai models.

@app.post("/squadra/aggiungi-manuale")
def aggiungi_atleta_manuale_squadra(req: AggiungiAtletaManualeRequest, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), utente=Depends(get_utente_corrente), db=Depends(get_db)):
    lega = db.query(League).filter(League.id == req.league_id).with_for_update().first()
    if not lega:
        raise HTTPException(status_code=404, detail="Lega non trovata")
    if lega.modalita != "asta":
        raise HTTPException(status_code=400, detail="Questa lega non è in modalità asta")
    squadra = db.query(Squadra).filter(Squadra.user_id == utente.id, Squadra.league_id == req.league_id).with_for_update().first()
    if not squadra:
        raise HTTPException(status_code=400, detail="Crea prima una squadra in questa lega")
    comp = competizione_corrente(db, lega.id)
    if comp and comp.fase != "mercato_aperto":
        raise HTTPException(status_code=400, detail="La fase della competizione non consente inserimenti in rosa")
    atleta = db.query(Athlete).filter(Athlete.id == req.atleta_id).first()
    if not atleta:
        raise HTTPException(status_code=404, detail="Atleta non trovato")
    if atleta in squadra.atleti:
        raise HTTPException(status_code=400, detail="Atleta già in squadra")
    if len(squadra.atleti) >= 16:
        raise HTTPException(status_code=400, detail="Squadra completa!")
    if req.prezzo < 0:
        raise HTTPException(status_code=400, detail="Prezzo non valido")
    if squadra.budget < req.prezzo:
        raise HTTPException(status_code=400, detail="Budget insufficiente")
    key = nuova_chiave_operazione(idempotency_key)
    if len(key) > 160:
        raise HTTPException(status_code=400, detail="Chiave operazione non valida")
    previous = db.query(TransazioneMercato).filter_by(chiave_idempotenza=key).first()
    if previous:
        if (previous.league_id, previous.squadra_id, previous.atleta_id, previous.tipo, previous.prezzo) != (req.league_id, squadra.id, req.atleta_id, "acquisto_asta", req.prezzo):
            raise HTTPException(status_code=409, detail="Chiave operazione già usata per un'altra richiesta")
        return {"message": "Acquisto già registrato", "budget_rimasto": squadra.budget}
    try:
        squadra.atleti.append(atleta)
        squadra.budget -= req.prezzo
        db.flush()
        db.execute(text(
            "UPDATE squadra_atleti SET prezzo_pagato = :prezzo WHERE squadra_id = :sid AND atleta_id = :aid"
        ), {"prezzo": req.prezzo, "sid": squadra.id, "aid": req.atleta_id})
        db.add(TransazioneMercato(
            chiave_idempotenza=key, league_id=req.league_id, squadra_id=squadra.id,
            atleta_id=atleta.id, competizione_id=comp.id if comp else None,
            tipo="acquisto_asta", prezzo=req.prezzo,
        ))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"message": f"{atleta.name} aggiunto alla squadra a {req.prezzo}cr!", "budget_rimasto": squadra.budget}

# Migrazione prezzo pagato non più necessaria: il nuovo schema viene creato direttamente dai models.


# Migrazione leghe v2 non più necessaria: il nuovo schema viene creato direttamente dai models.


def aggiorna_risultati_finali_evento(db, evento):
    """Fetch newly published official finals and refresh live FantaRoller points."""
    if not evento.url_risultati or evento.stato != "attivo":
        return None
    index_response = http_requests.get(evento.url_risultati, headers=ROLLERGAMES_HEADERS, timeout=20)
    index_response.raise_for_status()
    links = final_classification_links(index_response.text, evento.url_risultati)
    if not links:
        logger.info("Nessuna classifica finale supportata per l'evento %s", evento.id)
        return {"classifiche_totali": 0, "classifiche_pronte": 0}

    stored_by_url = {
        row.url: row for row in db.query(RisultatoGaraFinale).filter_by(evento_id=evento.id).all()
    }
    for row in stored_by_url.values():
        row.atteso = False
    for item in links:
        row = stored_by_url.get(item["url"])
        if row is None:
            row = RisultatoGaraFinale(
                evento_id=evento.id, index_url=evento.url_risultati,
                url=item["url"], categoria=item["categoria"], atteso=True,
            )
            db.add(row)
            stored_by_url[item["url"]] = row
        row.categoria = item["categoria"]
        row.index_url = evento.url_risultati
        row.atteso = True
        try:
            response = http_requests.get(item["url"], headers=ROLLERGAMES_HEADERS, timeout=20)
            response.raise_for_status()
            parsed = parse_final_classification(response.text, item["categoria"])
            if parsed:
                row.risultati_json = json.dumps(parsed, ensure_ascii=False)
                row.aggiornato_il = datetime.now(timezone.utc)
        except Exception as exc:
            # Keep a previously read final if RollerGames is temporarily unavailable.
            logger.warning("Lettura classifica finale non riuscita (%s): %s", item["categoria"], exc)

    db.flush()
    status = riepilogo_risultati_finali(db, evento.id)
    all_results = db.query(RisultatoGaraFinale).filter(
        RisultatoGaraFinale.evento_id == evento.id,
        RisultatoGaraFinale.index_url == evento.url_risultati,
        RisultatoGaraFinale.risultati_json.isnot(None),
    ).all()
    if not all_results:
        db.commit()
        return status

    athletes_by_category_name = {}
    athletes_by_name = {}
    for athlete in db.query(Athlete).all():
        normalized = normalize_name(athlete.name)
        key = (athlete.categoria, normalized)
        athletes_by_category_name.setdefault(key, []).append(athlete)
        athletes_by_name.setdefault(normalized, []).append(athlete)

    points_by_athlete = {}
    category_by_athlete = {}
    participations_by_athlete = {}
    for race in all_results:
        try:
            data = json.loads(race.risultati_json)
        except (TypeError, ValueError):
            continue
        athletes_by_bib = {}
        for participant in data.get("partecipanti", []):
            athlete = match_unique_athlete(
                participant.get("nome"), race.categoria,
                athletes_by_category_name, athletes_by_name,
            )
            if athlete:
                athletes_by_bib[participant["pettorale"]] = athlete
        for result in data.get("risultati", []):
            athlete = athletes_by_bib.get(result["pettorale"])
            if athlete:
                points_by_athlete[athlete.id] = points_by_athlete.get(athlete.id, 0) + points_for_place(result["posizione"])
                category_by_athlete[athlete.id] = race.categoria
                participations_by_athlete[athlete.id] = participations_by_athlete.get(athlete.id, 0) + 1
        for penalty in data.get("sanzioni", []):
            athlete = athletes_by_bib.get(penalty["pettorale"])
            if athlete:
                points_by_athlete[athlete.id] = points_by_athlete.get(athlete.id, 0) - int(penalty["punti"])
                category_by_athlete[athlete.id] = race.categoria

    if points_by_athlete:
        db.query(PuntiEvento).filter(PuntiEvento.evento == evento.nome).delete(synchronize_session=False)
        for athlete_id, points in points_by_athlete.items():
            db.add(PuntiEvento(
                atleta_id=athlete_id, evento=evento.nome,
                categoria=category_by_athlete[athlete_id], punti=points,
            ))
        db.flush()
        totals = {}
        appearances = {}
        for row in db.query(PuntiEvento).all():
            totals[row.atleta_id] = totals.get(row.atleta_id, 0) + (row.punti or 0)
            if row.evento != evento.nome:
                appearances[row.atleta_id] = appearances.get(row.atleta_id, 0) + 1
        for athlete in db.query(Athlete).all():
            athlete.punti = totals.get(athlete.id, 0)
            athlete.gare = appearances.get(athlete.id, 0) + participations_by_athlete.get(athlete.id, 0)

        competitions = db.query(CompetizioneLega).filter_by(evento_id=evento.id).all()
        for competition in competitions:
            if competition.fase not in {"in_corso", "risultati_inseriti", "punteggi_calcolati"}:
                continue
            db.query(PuntiCompetizione).filter_by(competizione_id=competition.id).delete(synchronize_session=False)
            db.add_all(
                PuntiCompetizione(competizione_id=competition.id, atleta_id=athlete_id, punti=points)
                for athlete_id, points in points_by_athlete.items()
            )

    db.commit()
    logger.info(
        "Risultati live evento %s: %s/%s classifiche finali, %s atleti con punti",
        evento.id, status["classifiche_pronte"], status["classifiche_totali"], len(points_by_athlete),
    )
    return status


def aggiorna_evento_attivo(event_id):
    db = SessionLocal()
    try:
        if db.bind.dialect.name == "postgresql":
            locked = db.execute(text("SELECT pg_try_advisory_xact_lock(20261130, 42)")).scalar()
            if not locked:
                db.rollback()
                return {"riprova": True}
        event = db.query(EventoCatalogo).filter_by(id=event_id, stato="attivo").first()
        if not event or not event.url_risultati:
            return {"interrompi": True}
        # RollerGames may publish additional final classifications later;
        # always re-read the index, even when all currently listed finals are ready.
        return aggiorna_risultati_finali_evento(db, event)
    except Exception:
        db.rollback()
        logger.exception("Controllo classifiche finali fallito per evento %s", event_id)
        return {"errore": True}
    finally:
        db.close()


def programma_controllo_risultati(evento):
    loop = getattr(app.state, "loop_monitor_risultati", None)
    if loop is None or loop.is_closed():
        return
    loop.call_soon_threadsafe(
        _aggiorna_evento_monitor_su_loop,
        evento.id,
        evento.stato == "attivo" and bool(evento.url_risultati),
    )


def _aggiorna_evento_monitor_su_loop(event_id, attivo):
    event_ids = getattr(app.state, "eventi_monitor_risultati", None)
    signal = getattr(app.state, "segnale_monitor_risultati", None)
    if event_ids is None or signal is None:
        return
    if attivo:
        event_ids.add(event_id)
    else:
        event_ids.discard(event_id)
    signal.set()


async def _monitor_risultati_finali():
    while True:
        signal = app.state.segnale_monitor_risultati
        await signal.wait()
        signal.clear()
        while app.state.eventi_monitor_risultati:
            event_id = next(iter(app.state.eventi_monitor_risultati))
            status = await asyncio.to_thread(aggiorna_evento_attivo, event_id)
            if status and status.get("interrompi"):
                app.state.eventi_monitor_risultati.discard(event_id)
                continue
            try:
                await asyncio.wait_for(signal.wait(), timeout=300)
            except asyncio.TimeoutError:
                pass
            signal.clear()


@app.on_event("startup")
async def avvia_monitor_risultati_finali():
    app.state.loop_monitor_risultati = asyncio.get_running_loop()
    app.state.eventi_monitor_risultati = set()
    app.state.segnale_monitor_risultati = asyncio.Event()
    db = SessionLocal()
    try:
        app.state.eventi_monitor_risultati.update(
            row.id for row in db.query(EventoCatalogo.id).filter(
                EventoCatalogo.stato == "attivo", EventoCatalogo.url_risultati.isnot(None)
            ).all()
        )
    finally:
        db.close()
    app.state.monitor_risultati_finali = asyncio.create_task(_monitor_risultati_finali())
    if app.state.eventi_monitor_risultati:
        app.state.segnale_monitor_risultati.set()


@app.on_event("shutdown")
async def arresta_monitor_risultati_finali():
    task = getattr(app.state, "monitor_risultati_finali", None)
    if task:
        task.cancel()
