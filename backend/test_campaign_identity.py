"""Changing opening tick, resuming a mission and linking a pre-asset journal."""
import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest
import ra2_campaign_memory as history
from game_campaign import fingerprint
from game_realtime import Sample
from test_campaign_replay import journal, state


def test_relative_explicit_profiles_keep_distinct_archives(monkeypatch, tmp_path):
    from viewer_learning import _home

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DSH_HOME", raising=False)
    monkeypatch.delenv("DAFEIYU_PREFILL_HOME", raising=False)
    assert _home(None) is None
    one = history.profile(tmp_path / "local.db", _home("one"))
    monkeypatch.setenv("DSH_HOME", "two")
    two = history.profile(tmp_path / "local.db", _home(None))
    assert one.profile != two.profile
    assert _home("one") == tmp_path.resolve() / "one"
    assert _home(None) == tmp_path.resolve() / "two"


@pytest.fixture
def old_run():
    from test_campaign_replay import ReplayTests

    test = ReplayTests()
    test.setUp()
    try:
        asset = test.home / "map"
        asset.write_bytes(b"first launch")
        root, book, obs = test.attempt(finish=True)
        yield test, root, book, obs, asset
    finally:
        test.doCleanups()


def attach(test, root, asset):
    return history.bind_recording(history.profile(test.db, test.home), root, [asset])


def open_run(test, asset, name="new", **kwargs):
    folder = test.home / name
    folder.mkdir(exist_ok=True)
    world = state(name, 16, 2)
    for d in ("owned", "entities"):
        world[d].pop("b", None)
    obs = Sample(name, 16, world, 300)
    journal(folder / "observations.jsonl.gz", [obs])
    book = history.CampaignMemory.start(
        test.db, kwargs.get("home", test.home), folder, kwargs.get("brief", "level"), obs,
        kwargs.get("resume", False), assets=[asset],
    )
    if not kwargs.get("resume"):
        history.atomic(folder / "本地机制回执.json", {"campaignBinding": book.binding})
    return book


def test_old_run_matches_by_exact_launch_files_not_spawn_or_name(old_run):
    test, root, old, obs, asset = old_run
    assert not open_run(test, asset, "before").old.items
    assert attach(test, root, asset)
    assert not attach(test, root, asset)
    linked = open_run(test, asset)
    assert list(linked.old.pin) == ["one"]
    assert linked.old.items[0]["sourceScope"] == old.board != linked.board
    assert linked.old.items[0]["scope"] == linked.board
    assert "我以为" in linked.intro([])
    assert open_run(test, asset, resume=True).binding == linked.binding
    assert not open_run(test, asset, "before", resume=True).old.items
    assert not open_run(test, asset, "brief", brief="other").old.items
    assert not open_run(test, asset, "account", home=test.home / "alien").old.items
    base = old.archive.load(old.board, "different", 300)[0]
    assert fingerprint(base) == json.loads((root / "同关背板.json").read_text("utf8"))["digest"]
    assert history.scope("level", obs[0].world) == old.board
    asset.write_bytes(b"other map")
    assert not open_run(test, asset, "other").old.items
    with pytest.raises(ValueError):
        open_run(test, asset, resume=True)
    with pytest.raises(ValueError):
        attach(test, root, asset)
    with pytest.raises(ValueError):
        history.bind_recording(old.archive, root, [asset], write=False)


def test_receipt_profile_archive_and_digest_are_required(old_run):
    test, root, _old, _, asset = old_run
    with pytest.raises(ValueError):
        history.bind_recording(history.profile(test.db, test.home / "wrong"), root, [asset])
    with pytest.raises(ValueError):
        history.checked_recording(history.profile(test.db, test.home / "wrong"), root)
    assert attach(test, root, asset)
    with closing(sqlite3.connect(test.db)) as db, db:
        db.execute("UPDATE game_campaign_attempts_v1 SET payload='{}'")
    with pytest.raises(ValueError):
        open_run(test, asset)


def test_bad_source_scope_cannot_load_or_block_unrelated_resume(old_run):
    test, root, _, _, asset = old_run
    assert not open_run(test, asset, "unrelated").old.items
    assert attach(test, root, asset)
    with closing(sqlite3.connect(test.db)) as db, db:
        db.execute("UPDATE game_campaign_attempts_v1 SET scope='different'")
    with pytest.raises(ValueError, match="association"):
        open_run(test, asset)
    assert not open_run(test, asset, "unrelated", resume=True).old.items


def test_new_native_attempt_with_assets_is_replayable(old_run):
    test, _, _, _, asset = old_run
    folder, base, obs = test.attempt("new", 200)
    (folder / history.PIN).unlink()
    bound = history.CampaignMemory.start(test.db, test.home, folder, "level", obs[0], False,
                                         assets=[asset])
    file = folder / "本地机制回执.json"
    meta = json.loads(file.read_text("utf8"))
    meta["campaignBinding"] = bound.binding
    history.atomic(file, meta)
    bound.finish(folder)
    assert history.from_match(folder)["scope"] == bound.board != base.board
    assert set(open_run(test, asset, "next").old.pin) == {"new"}
    assert not attach(test, folder, asset)
    sample = deepcopy(obs[0])
    sample.world["player"] = 2
    assert history.scope("level", sample.world, history.asset_key([asset])) != bound.board
    with pytest.raises(ValueError, match="player changed"):
        history.CampaignMemory.start(test.db, test.home, folder, "level", sample, True, assets=[asset])
    asset.write_bytes(b"")
    with pytest.raises(ValueError):
        history.asset_key([asset])


def test_resume_rejects_wrong_map_before_starting_or_rewriting(old_run):
    from types import SimpleNamespace

    import ra2_campaign

    test, _, _, _, asset = old_run
    open_run(test, asset)
    out = test.home / "new"
    history.atomic(out / "model-binding.json", {"session": "new"})
    history.atomic(out / "match-mode.json", {"mode": "campaign", "session": "new", "channel": "only"})
    files = {f.name: f.read_bytes() for f in out.iterdir()}
    args = SimpleNamespace(output=out, channel="only", brief="level", skill=test.home, live_backend=test.home,
                           experience=test.db, viewer_home=test.home, sample_ms=100, scenario_asset=None)
    with pytest.raises(ValueError, match="Scenario mismatch"):
        ra2_campaign.run_owned(args)
    assert all((out / f).read_bytes() == raw for f, raw in files.items())
