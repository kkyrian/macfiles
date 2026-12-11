import copy
import unittest

from macfiles.common import ToolError
from macfiles.config import DEFAULT, hierarchy, select, validate


def inventory():
    return {"accounts": [{"id": "a", "name": "iCloud"}, {"id": "b", "name": "Other"}],
            "folders": [
                {"id": "root", "name": "Work", "account_id": "a", "parent_id": None},
                {"id": "secret", "name": "Private", "account_id": "a", "parent_id": "root"},
                {"id": "deep", "name": "Nested", "account_id": "a", "parent_id": "secret"},
                {"id": "slash", "name": "Work/Private", "account_id": "a", "parent_id": None},
                {"id": "other", "name": "Private", "account_id": "b", "parent_id": None},
            ]}


class ConfigTests(unittest.TestCase):
    def test_defaults_copy_all(self):
        self.assertTrue(validate(copy.deepcopy(DEFAULT))["notes"]["enabled"])

    def test_unknown_config_key_rejected(self):
        config = copy.deepcopy(DEFAULT)
        config["notes"]["exlcude"] = []
        with self.assertRaises(ToolError):
            validate(config)

    def test_bad_boolean(self):
        config = copy.deepcopy(DEFAULT)
        config["notes"]["enabled"] = "false"
        with self.assertRaises(ToolError):
            validate(config)

    def test_subtree_exclusion_wins(self):
        folders = hierarchy(inventory())
        section = {"include": "all", "exclude": [{"id": "secret", "label": "iCloud / Work / Private"}]}
        self.assertEqual(select(section, folders, notes=True), {"root", "slash", "other"})

    def test_same_names_and_slash_do_not_collide(self):
        folders = hierarchy(inventory())
        section = {"include": "all", "exclude": [{"id": "secret", "label": "iCloud / Work / Private"}]}
        self.assertEqual(select(section, folders, notes=True), {"root", "slash", "other"})

    def test_reversed_inventory_preserves_parent(self):
        data = inventory()
        data["folders"].reverse()
        self.assertEqual(hierarchy(data)["deep"]["path"], ["Work", "Private", "Nested"])

    def test_missing_parent(self):
        data = inventory()
        data["folders"][0]["parent_id"] = "missing"
        with self.assertRaises(ToolError):
            hierarchy(data)

    def test_cycle(self):
        data = inventory()
        data["folders"][0]["parent_id"] = "deep"
        with self.assertRaises(ToolError):
            hierarchy(data)

    def test_cross_account_parent(self):
        data = inventory()
        data["folders"][0]["parent_id"] = "other"
        with self.assertRaises(ToolError):
            hierarchy(data)

    def test_unknown_exclusion_is_not_ignored(self):
        with self.assertRaises(ToolError):
            select({"include": "all", "exclude": ["typo"]}, hierarchy(inventory()), notes=True)

    def test_ambiguous_account(self):
        data = inventory()
        data["accounts"][1]["name"] = "iCloud"
        data["folders"].append({"id": "duplicate", "name": "Work", "account_id": "b", "parent_id": None})
        with self.assertRaises(ToolError):
            select({"include": [{"account": "iCloud", "path": ["Work"]}], "exclude": []}, hierarchy(data), notes=True)

    def test_empty_selection(self):
        self.assertEqual(select({"include": "all", "exclude": [{"id": key, "label": key} for key in ("root", "slash", "other")]}, hierarchy(inventory()), notes=True), set())
