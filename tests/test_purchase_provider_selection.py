from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read_repo_file(path):
    return (ROOT / path).read_text(encoding="utf-8")


def test_data_purchase_starts_without_a_selected_network():
    template = read_repo_file("templates/web/buy_data.html")
    route = read_repo_file("web.py")

    assert 'value="" disabled {{ \'selected\' if not network else \'\' }}' in template
    assert 'network = ""  # Customer must explicitly choose a network on the purchase page.' in route
    assert 'Choose a network before purchasing data.' in route
    assert 'Please choose a network first.' in template


def test_airtime_purchase_starts_without_a_selected_network():
    template = read_repo_file("templates/web/buy_airtime.html")
    route = read_repo_file("web.py")

    assert 'id="network-input" value="" required' in template
    assert 'class="carrier-item active" data-network="MTN"' not in template
    assert "var currentNetwork = '';" in template
    assert "Choose a network before purchasing airtime." in route
    assert "Please choose a network first." in template


def test_phone_detection_does_not_select_airtime_or_data_network():
    data_template = read_repo_file("templates/web/buy_data.html")
    airtime_template = read_repo_file("templates/web/buy_airtime.html")

    assert "switchNetwork(detected);" not in data_template
    assert "window.airtimeSelectNetwork(detected);" not in airtime_template


def test_cable_purchase_starts_without_a_selected_provider():
    template = read_repo_file("templates/web/buy_cable.html")
    route = read_repo_file("web.py")

    assert 'value="{{ provider|upper if provider else \'\' }}"' in template
    assert 'provider = (request.args.get("provider") or "").upper()' in route
    assert "Choose a TV provider before purchasing." in route
    assert "Choose a TV provider above to view available plans." in template
