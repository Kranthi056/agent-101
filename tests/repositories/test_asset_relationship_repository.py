"""Unit tests for AssetRelationshipRepository (MOCKED — no live MySQL server)."""

from __future__ import annotations

import unittest

from app.repositories.asset_relationship_repository import AssetRelationshipRepository
from database.exceptions import DatabaseQueryError


class _StubRelRepo(AssetRelationshipRepository):
    def __init__(self, nodes: dict[int, dict]):
        super().__init__(pool=None)
        self._nodes = nodes
        self.updates: list[tuple[str, tuple]] = []

    def _get_node(self, asset_pk, workbook_id, *, now=None, connection=None):
        node = self._nodes.get(int(asset_pk))
        if node and node["workbook_id"] == workbook_id:
            return node
        return None

    def execute(self, sql, params=None, *, connection=None):
        self.updates.append((sql, tuple(params or ())))
        return 1

    def fetch_all(self, sql, params=None, *, connection=None):
        return []


class TestAssetRelationshipRepository(unittest.TestCase):
    def test_rejects_self_parent_link(self):
        repo = _StubRelRepo({})
        with self.assertRaises(DatabaseQueryError):
            repo.set_parent_domain_link(5, 5, "wb-1")

    def test_rejects_circular_hierarchy(self):
        repo = _StubRelRepo(
            {
                1: {"id": 1, "workbook_id": "wb-1", "domain_or_subdomain": "example.co.in", "parent_domain_id": 2, "parent_registered_root_domain": "example.co.in"},
                2: {"id": 2, "workbook_id": "wb-1", "domain_or_subdomain": "sub.example.co.in", "parent_domain_id": None, "parent_registered_root_domain": "example.co.in"},
            }
        )
        with self.assertRaises(DatabaseQueryError):
            repo.set_parent_domain_link(2, 1, "wb-1")

    def test_rejects_mismatched_multi_label_root_domain(self):
        repo = _StubRelRepo(
            {
                1: {"id": 1, "workbook_id": "wb-1", "domain_or_subdomain": "alpha.co.in", "parent_domain_id": None, "parent_registered_root_domain": None},
                2: {"id": 2, "workbook_id": "wb-1", "domain_or_subdomain": "portal.beta.co.in", "parent_domain_id": None, "parent_registered_root_domain": None},
            }
        )
        with self.assertRaises(DatabaseQueryError):
            repo.set_parent_domain_link(2, 1, "wb-1")

    def test_allows_valid_multi_label_root_domain_link(self):
        repo = _StubRelRepo(
            {
                1: {"id": 1, "workbook_id": "wb-1", "domain_or_subdomain": "alpha.gov.in", "parent_domain_id": None, "parent_registered_root_domain": None},
                2: {"id": 2, "workbook_id": "wb-1", "domain_or_subdomain": "portal.alpha.gov.in", "parent_domain_id": None, "parent_registered_root_domain": None},
            }
        )
        rc = repo.set_parent_domain_link(2, 1, "wb-1")
        self.assertEqual(rc, 1)
        sql, params = repo.updates[0]
        self.assertIn("SET `parent_domain_id` = %s", sql)
        self.assertEqual(params[0], 1)
        self.assertEqual(params[1], "alpha.gov.in")


if __name__ == "__main__":
    unittest.main()
