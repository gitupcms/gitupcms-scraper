"""python3 -m unittest test_services (in scraper/engine)."""
import pathlib, unittest

import maps

PAGE = pathlib.Path(__file__).resolve().parents[2] / ".orkestra" / "spike-services-page.txt"


class ParseServices(unittest.TestCase):
    def test_spike_page(self):
        if not PAGE.exists():
            self.skipTest("no spike page")
        self.assertEqual(maps.parse_services(PAGE.read_text()),
                         ["Mechanical Engineering", "Consultation", "Project management", "Design"])

    def test_block(self):
        text = "x\nPlumber in Austin‧Open\nBoiler repair\nGas fitting\nBoiler repair\nAll services\nWeb results"
        self.assertEqual(maps.parse_services(text), ["Boiler repair", "Gas fitting"])
        self.assertEqual(maps.parse_services("4.9(49)\n\n1.2K+\nA\nAll services"), ["A"])

    def test_none(self):
        self.assertEqual(maps.parse_services(""), [])
        self.assertEqual(maps.parse_services("Services\nWeb results"), [])
        self.assertEqual(maps.parse_services("All services"), [])
        self.assertEqual(maps.parse_services("\n".join(["s"] * 40) + "\nAll services"), [])


if __name__ == "__main__":
    unittest.main()


class DialogServices(unittest.TestCase):
    def test_list_without_website_phone_and_title_tail(self):
        t = "Hizmetler\nAntika restorasyonu\nDöşeme onarımı\nwww.x.com\n05069009401 İstanbul\n"
        self.assertEqual(maps.parse_dialog_services(t), ["Antika restorasyonu", "Döşeme onarımı"])
        t = "Services\nDesign\nOtomobile Dönüşüm Merkezi"
        self.assertEqual(maps.parse_dialog_services(t, "Özçağrı Otomobile Dönüşüm Merkezi Tuzla"), ["Design"])
        self.assertEqual(maps.parse_dialog_services("Feedback\nx"), [])
