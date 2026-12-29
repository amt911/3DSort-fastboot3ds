"""Prevent mixing pre-injection NAND positions with post-write SD positions."""
import hashlib
from pathlib import Path
import pytest
from app import Api, build_api
from core.sdcard import id0_from_movable


def setup():
    api = build_api(mock=True)
    api.get_state()
    sd3 = Path(api.sd_root) / '3DSort'
    sd3.mkdir(exist_ok=True)
    regional = sd3 / f'homemenu_save_{api._nand_save_id()}.bin'
    regional.write_bytes(Path(api.container_path).read_bytes())
    Path(str(regional) + '.sha').write_bytes(hashlib.sha256(regional.read_bytes()).digest())
    api.import_sd()
    return api, sd3, regional


def positions(state):
    return {i['key']: (i['folder'], i['pos']) for i in state['items'] + state['system'] if i['key']}


def test_injection_survives_import_and_restart_with_regional_dump():
    api, sd3, regional = setup()
    expected = positions(api.swap_items('g:0', 'n:0'))
    assert 'error' not in api.write_sd()
    payload = sd3 / 'homemenu_save_new.bin'
    desired = payload.read_bytes()
    (sd3 / 'inject_done.sha').write_bytes(hashlib.sha256(desired).digest())
    assert positions(api.verify_inject()) == expected
    assert regional.read_bytes() == desired
    assert not Path(str(regional) + '.sha').exists()
    assert not (sd3 / 'homemenu_save.bin.sha').exists()
    for _ in range(2):
        result = api.import_sd()
        assert positions(result) == expected
        assert not result['layoutErrors']
    restarted = Api(api.save3ds, api.sd_root, api.workdir, api.backups)
    assert positions(restarted.get_state()) == expected
    restarted.swap_items('g:0', 'n:0')
    assert '3DSort_dump' in restarted.write_sd()['error']
    # Fresh dump with identical bytes must restore the missing canonical SHA.
    Path(str(regional) + '.sha').write_bytes(hashlib.sha256(desired).digest())
    restarted.import_sd()
    assert (sd3 / 'homemenu_save.bin.sha').read_bytes() == hashlib.sha256(desired).digest()
    restarted.swap_items('g:0', 'n:0')
    assert 'error' not in restarted.write_sd()


def test_pending_import_does_not_overwrite_anchor():
    api, sd3, regional = setup()
    api.swap_items('g:0', 'n:0')
    api.write_sd()
    original = (sd3 / 'homemenu_save.bin').read_bytes()
    regional.write_bytes(b'changed dump')
    assert api._find_container().name == 'homemenu_save_new.bin'
    assert (sd3 / 'homemenu_save.bin').read_bytes() == original
    # The pending marker lives in the app workdir, not on the card: another
    # card (no payload) must still open from its own dump.
    (sd3 / 'homemenu_save_new.bin').unlink()
    assert api._find_container() == regional


def test_missing_regional_sha_clears_canonical_anchor():
    api, sd3, regional = setup()
    Path(str(regional) + '.sha').unlink()
    api._find_container()
    assert not (sd3 / 'homemenu_save.bin.sha').exists()


def test_payload_must_match_receipt_before_promotion():
    api, sd3, regional = setup()
    original = regional.read_bytes()
    api.swap_items('g:0', 'n:0')
    api.write_sd()
    payload = sd3 / 'homemenu_save_new.bin'
    (sd3 / 'inject_done.sha').write_bytes(hashlib.sha256(payload.read_bytes()).digest())
    good = payload.read_bytes()
    payload.write_bytes(good[:-1] + bytes([good[-1] ^ 0xFF]))  # one flipped tail byte
    with pytest.raises(ValueError, match='payload changed'):
        api.verify_inject()
    assert regional.read_bytes() == original
    assert api._pending_path().exists()
    # The import path must not lock the app out: the pending inject stays and
    # SYNC can still reach Verify/Cancel. Mark as done refuses the bad payload.
    assert 'error' not in api.import_sd()
    assert api._pending_path().exists()
    assert 'payload changed' in api.confirm_inject()['error']
    assert regional.read_bytes() == original


def test_previous_card_path_is_not_a_fallback(tmp_path):
    api, _, _ = setup()
    api._fallback_container = None
    old = api.container_path
    api.sd_root = tmp_path
    assert old.exists()
    assert api._find_container() is None


def test_new_console_dump_after_injection_is_not_replaced():
    api, sd3, regional = setup()
    api.swap_items('g:0', 'n:0')
    api.write_sd()
    payload = sd3 / 'homemenu_save_new.bin'
    (sd3 / 'inject_done.sha').write_bytes(hashlib.sha256(payload.read_bytes()).digest())
    # A subsequent console dump includes changed volatile bytes.
    from core.launcher import Launcher
    fresh = Launcher(payload.read_bytes())
    fresh.set_cart_pos(70)
    regional.write_bytes(fresh.serialize())
    Path(str(regional) + '.sha').write_bytes(hashlib.sha256(regional.read_bytes()).digest())
    result = api.verify_inject()
    assert next(i for i in result['system'] if i['key'] == 'cart')['pos'] == 70
    assert regional.read_bytes() == fresh.serialize()


def test_write_refuses_a_payload_without_the_staged_layout(monkeypatch):
    """The published container is read back before anything reaches the card: a
    payload holding another layout must abort the write, not get injected."""
    api, sd3, regional = setup()
    api.swap_items('g:0', 'n:0')
    monkeypatch.setattr(api.save3ds, 'nand_import', lambda *a: None)
    with pytest.raises(RuntimeError, match='staged layout'):
        api.write_sd()
    assert not (sd3 / 'homemenu_save_new.bin').exists()
    assert api._pending_inject_info() is None
    assert api._recovery_info() is None


def console_card(root, key_byte, with_key):
    """Synthetic card of the console whose movable KeyY is `key_byte` repeated."""
    movable = bytes(0x110) + bytes([key_byte]) * 16 + bytes(16)
    (root / 'Nintendo 3DS' / id0_from_movable(movable) / ('b' * 32) / 'extdata' /
     '00000000' / '0000008f').mkdir(parents=True)
    (root / '3DSort').mkdir()
    (root / '3DSort' / 'boot9.bin').write_bytes(b'9')
    if with_key:
        (root / '3DSort' / 'movable.sed').write_bytes(movable)
    return root


def keyed_api(tmp_path):
    api = build_api(mock=True)
    api.save3ds.boot9 = api.save3ds.movable = tmp_path / 'missing'
    return api


def test_failed_switch_to_another_console_drops_the_old_grid(tmp_path):
    api = keyed_api(tmp_path)
    assert 'error' not in api.set_sd_root(str(console_card(tmp_path / 'a', 1, True)))
    assert 'error' in api.set_sd_root(str(console_card(tmp_path / 'b', 2, False)))
    assert api.get_setup_state()['stage'] in ('no_keys', 'stale_keys')
    assert 'error' in api.get_state()


def test_failed_import_of_a_card_swapped_in_place_drops_the_old_grid(tmp_path):
    api = keyed_api(tmp_path)
    mount = console_card(tmp_path / 'sd', 1, True)
    assert 'error' not in api.set_sd_root(str(mount))
    mount.rename(tmp_path / 'removed')
    console_card(mount, 2, False)
    assert 'error' in api.import_sd()
    assert api.get_setup_state()['stage'] in ('no_keys', 'stale_keys')


def test_switch_to_a_card_without_home_data_drops_the_old_grid(tmp_path):
    api = keyed_api(tmp_path)
    assert 'error' not in api.set_sd_root(str(console_card(tmp_path / 'a', 1, True)))
    (tmp_path / 'b' / 'Nintendo 3DS').mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        api.set_sd_root(str(tmp_path / 'b'))
    assert api.get_setup_state()['stage'] != 'ready'


def test_failed_import_of_the_same_console_keeps_staged_edits(tmp_path):
    api = keyed_api(tmp_path)
    card = console_card(tmp_path / 'a', 1, True)
    assert 'error' not in api.set_sd_root(str(card))
    api.swap_items('g:0', 'g:1')
    (card / '3DSort' / 'boot9.bin').unlink()
    assert 'error' in api.import_sd()
    assert api.staging.staged
