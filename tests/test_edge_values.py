"""The demo gateway must never be opened by accident or to more people than listed."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "add_edge_values", ROOT / "scripts" / "add_edge_values.py"
)
assert _spec and _spec.loader
edge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(edge)


def test_without_a_dns_label_the_app_stays_private() -> None:
    assert edge.edge_values("", "8.8.8.8/32") is None


def test_listed_addresses_are_accepted() -> None:
    values = edge.edge_values("my-demo", "8.8.8.8/32, 1.1.1.0/24")
    assert values == {
        "enabled": True,
        "dnsLabel": "my-demo",
        "allowedCidrs": ["8.8.8.8/32", "1.1.1.0/24"],
    }


@pytest.mark.parametrize(
    "cidrs",
    ["", "0.0.0.0/0", "8.0.0.0/8", "10.1.2.3/32", "not-an-address", "2001:4860::1/128"],
)
def test_an_empty_wide_private_or_broken_list_stops_the_deploy(cidrs: str) -> None:
    with pytest.raises(edge.BadEdgeSetting):
        edge.edge_values("my-demo", cidrs)


def test_a_rejected_address_is_not_printed(capsys, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("EDGE_DNS_LABEL", "my-demo")
    monkeypatch.setenv("EDGE_ALLOWED_CIDRS", "203.0.113.999/32")
    assert edge.main([str(tmp_path / "unused.json")]) == 1
    assert "203.0.113" not in capsys.readouterr().err


def test_the_block_is_added_beside_the_generated_values(monkeypatch, tmp_path) -> None:
    path = tmp_path / "values.json"
    path.write_text('{"environment": "prod"}', encoding="utf-8")
    monkeypatch.setenv("EDGE_DNS_LABEL", "my-demo")
    monkeypatch.setenv("EDGE_ALLOWED_CIDRS", "8.8.8.8/32")
    assert edge.main([str(path)]) == 0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["environment"] == "prod" and saved["edge"]["enabled"] is True
