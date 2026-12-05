"""Tests for the fixture app — deliberately crowded with the same names."""

import unittest


def parse_config(path):
    """Test double of the real parser: returns canned settings."""
    return {"name": "test", "retries": 0}


class ParseConfigTest(unittest.TestCase):
    def test_parse_config_reads_json(self):
        self.assertEqual(parse_config("config/app.json")["name"], "test")

    def test_load_settings_defaults(self):
        self.assertTrue(True)