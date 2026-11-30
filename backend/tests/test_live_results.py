import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live_results import (final_classification_links, match_unique_athlete,
                          parse_final_classification, points_for_place)


class LiveResultsTests(unittest.TestCase):
    def test_index_selects_only_final_classifications_in_fantasy_categories(self):
        index = """
        <a href="show.php?fn=RAF_25.htm">Classifica finale</a>
        <a href="show.php?fn=R1F_33.htm">Classifica finale</a>
        <a href="show.php?fn=ALF_16.htm">FINALE - risultati</a>
        <a href="show.php?fn=ESOF_12.htm">Classifica finale</a>
        """
        links = final_classification_links(
            index,
            "https://attivita.rollergames.it/corsa/bacheca_virtuale/segretari/408378/index.php",
        )
        self.assertEqual([link["categoria"] for link in links], ["Ragazze Femminile", "Ragazze Femminile"])
        self.assertTrue(all("show.php?fn=" in link["url"] for link in links))

    def test_parses_positions_and_sanctions_without_using_fisr_points_column(self):
        page = """
        <h3>500 m Sprint ALLIEVI F - CLASSIFICA FINALE</h3>
        <table>
          <tr><td>1</td><td>152</td><td>ANGELUCCI EVA</td><td>1260</td><td>CLUB</td><td>43.276</td><td></td><td>25</td></tr>
          <tr><td>21</td><td>250</td><td>ZORZI ALICE</td><td>3257</td><td>CLUB</td><td>44.000</td><td></td><td>2</td></tr>
          <tr><td></td><td>551</td><td>PIERACCINI MARCO</td><td>302</td><td>CLUB</td><td></td><td>Squalifica</td><td></td></tr>
          <tr><td></td><td>552</td><td>BIANCHI LUCA</td><td>302</td><td>CLUB</td><td></td><td>Diffida</td><td></td></tr>
          <tr><td></td><td>553</td><td>VERDI MARCO</td><td>302</td><td>CLUB</td><td></td><td>Ammonizione</td><td></td></tr>
          <tr><td></td><td>554</td><td>NERI PAOLO</td><td>302</td><td>CLUB</td><td></td><td>Espulsione</td><td></td></tr>
        </table>
        <p>Squalifica al n. 551 PIERACCINI MARCO · Diffida al n. 552</p>
        """
        parsed = parse_final_classification(page, "Allieve Femminile")
        self.assertIsNotNone(parsed)
        self.assertEqual([row["posizione"] for row in parsed["risultati"]], [1, 21])
        self.assertEqual(len(parsed["partecipanti"]), 6)
        self.assertEqual(
            {(item["pettorale"], item["tipo"], item["punti"]) for item in parsed["sanzioni"]},
            {("551", "squalifica", 50), ("552", "diffida", 20),
             ("553", "ammonizione", 10), ("554", "espulsione", 50)},
        )

    def test_position_points_match_the_visible_regulation_and_have_no_multiplier(self):
        self.assertEqual(
            [points_for_place(position) for position in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 20, 21)],
            [100, 85, 75, 65, 55, 50, 45, 40, 35, 30, 20, 20, 5],
        )

    def test_category_change_matches_only_a_globally_unique_full_name(self):
        athlete = object()
        self.assertIs(
            match_unique_athlete("Eva Angelùcci", "Ragazze Femminile", {}, {"eva angelucci": [athlete]}),
            athlete,
        )
        self.assertIsNone(
            match_unique_athlete("Eva Angelùcci", "Ragazze Femminile", {},
                                 {"eva angelucci": [athlete, object()]})
        )


if __name__ == "__main__":
    unittest.main()
