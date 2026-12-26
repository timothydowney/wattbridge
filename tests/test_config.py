from pathlib import Path

from wattbridge.config import BridgeConfig, DeviceEntry, load_config, save_config
from wattbridge.dircon_server import targets_from_config


def test_load_missing_config_returns_defaults(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "missing.json")
    assert cfg.dircon_port == 36866
    assert cfg.web_port == 8080
    assert cfg.mdns_host == "wattbridge"
    assert cfg.trainer is None
    assert cfg.hrm is None
    assert cfg.extras == []


def test_config_save_load_roundtrip_and_naming(tmp_path: Path) -> None:
    cfg_path = tmp_path / "wattbridge.json"
    cfg = BridgeConfig(
        device_name=None,
        serial_number=None,
        dircon_port=36867,
        web_port=8088,
        mdns_host="PainCave.local",
        trainer=DeviceEntry(address="C9:65:0D:ED:29:DE", name="Tacx Neo 2T 07103", last_rssi=-78),
        hrm=DeviceEntry(address="38:F9:F5:3E:78:88", name="EPIX PRO -", last_rssi=-53),
        extras=[DeviceEntry(address="DC:9D:7B:E2:CC:5D", name="Alpine 44255", last_rssi=-85)],
    )
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)

    assert loaded.dircon_port == 36867
    assert loaded.web_port == 8088
    assert loaded.mdns_host == "paincave"
    assert loaded.effective_serial() == "29DE"
    assert loaded.effective_broadcast_name() == "WattBridge 29DE"
    assert loaded.trainer is not None and loaded.trainer.last_rssi == -78
    assert loaded.hrm is not None and loaded.hrm.name == "EPIX PRO -"
    assert len(loaded.extras) == 1

    targets = targets_from_config(loaded)
    assert [t.role for t in targets] == ["trainer", "hrm", "extra1"]
    assert targets[0].required is True
    assert targets[1].required is False


def test_custom_name_and_serial_override() -> None:
    cfg = BridgeConfig(
        device_name="Tim's Pain Cave",
        serial_number="07103",
        trainer=DeviceEntry(address="C9:65:0D:ED:29:DE"),
    )
    assert cfg.effective_serial() == "07103"
    assert cfg.effective_broadcast_name() == "Tim's Pain Cave"

    cfg.device_name = None
    assert cfg.effective_broadcast_name() == "WattBridge 07103"
