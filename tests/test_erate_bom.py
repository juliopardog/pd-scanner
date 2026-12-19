from scanner.erate.bom import extract_bom


def test_mixed():
    bom = extract_bom([dict(function="Switches", quantity="24", manufacturer="Cisco Meraki",
                            narrative="24 Cisco Meraki switches")],
                      "Qty: 48 Aruba APs", "10x APC Smart-UPS, 500 ft Cat6A cabling")
    assert bom["categories"] == ["access_points", "cabling", "switches", "ups"]
    assert bom["oems"] == ["APC", "Aruba", "Cisco", "Meraki"]
    assert bom["total_units"] == 82
    assert "500 ft Cabling" in bom["summary"]
    assert len(bom["items"]) == 4


def test_services():
    bom = extract_bom([dict(function="Fiber", unit="meters", quantity="200"),
                       dict(service_type="Firewalls", make_model="Palo Alto Networks", quantity=4),
                       dict(description="2 Juniper Mist routers, 3 TrippLite racks")])
    assert bom["total_units"] == 9
    assert bom["oems"] == ["Juniper", "Mist", "Palo Alto", "Tripp Lite"]


def test_empty():
    for rows in (None, {}, 12, [None, "bad", {"quantity": [], "function": {}}]):
        assert extract_bom(rows, None, {})["summary"] == ""


def test_distinct_brands_and_port_counts():
    bom = extract_bom([], description="2 Cisco switches, 2 Juniper switches, 48-port switches")
    assert bom["total_units"] == 4
