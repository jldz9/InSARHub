"""Every query ASF_Base_Downloader.search() builds must be one asf_search accepts.

search() turns ``asdict(config)`` into ``asf.search(**opts)``, minus the fields
in ``_NON_SEARCH_FIELDS``. ``asf_search.search`` has a closed keyword signature
(no ``**kwargs``), so any config field that is neither excluded nor an
asf_search parameter makes the call raise ``TypeError``. Before the retry loop
was hardened that TypeError was retried with 2+4+...+512 s of backoff (~17 min)
before it surfaced.

These tests pin that invariant by behaviour: they run the real search() for
every registered ASF downloader with ``asf.search`` replaced by a fake that
binds the kwargs against the *installed* asf_search signature (so it fails
exactly like the real call, with no network), and ``time.sleep`` replaced by a
tripwire so a regression fails in milliseconds instead of 17 minutes.

There is deliberately no allow-list of "known unaccepted" fields: every field a
user can set either reaches asf_search under a name it accepts or is listed in
``_NON_SEARCH_FIELDS``.

Retired config fields (``ASF_Base_Config._retired_fields``, today only
``stack_from_id``) are the one deliberate exception to "every field is
forwarded": they stay dataclass fields so old saved configs load, but search()
refuses them on an AOI search and never sends them. The last section pins that
machinery generically, with a hypothetical second retired field, and that every
ValueError search() raises is plain text (no ANSI codes) because the GUI shows
``str(e)`` verbatim.
"""
from __future__ import annotations

import dataclasses
import inspect
from typing import ClassVar

import pytest

from _asf_fakes import fake_product, install_fake_asf

AOI = [-113.05, 37.74, -112.68, 38.00]          # W, S, E, N


def _asf_downloaders():
    import insarhub.downloader  # noqa: F401  (registers the downloaders)
    from insarhub.core.registry import Downloader
    from insarhub.downloader.asf_base import ASF_Base_Downloader
    return sorted(n for n, c in Downloader._registry.items()
                  if issubclass(c, ASF_Base_Downloader))


@pytest.fixture
def asf_calls(monkeypatch):
    """Record asf.search() kwargs, binding them to the real signature."""
    import asf_search
    from insarhub.downloader import asf_base

    real_sig = inspect.signature(asf_search.search)
    calls: list[dict] = []

    def fake_search(**kwargs):
        real_sig.bind(**kwargs)          # TypeError for an unknown kwarg, like the real call
        calls.append(kwargs)
        return []                        # empty -> search() raises ValueError("... any result")

    def no_backoff(seconds):
        raise AssertionError(f"search() entered its retry backoff ({seconds}s): "
                             "the first asf.search() call raised")

    monkeypatch.setattr(asf_base.asf, "search", fake_search)
    monkeypatch.setattr(asf_base.asf, "granule_search",
                        lambda *a, **k: pytest.fail("granule_search used for a parameter search"))
    monkeypatch.setattr(asf_base.time, "sleep", no_backoff)
    return calls


def _search(downloader, calls):
    with pytest.raises(ValueError, match="does not return any result"):
        downloader.search()
    assert len(calls) == 1, calls
    return calls[0]


def _forwarded_fields(downloader):
    """Config fields search() sends to asf.search() when set.

    Retired fields are subtracted via the config's own ``_retired_fields`` too:
    search() refuses them when set (so filling one would test the refusal, not
    the kwargs), and a config subclass may retire a field the downloader's
    class-level ``_NON_SEARCH_FIELDS`` does not list.
    """
    retired = getattr(type(downloader.config), "_retired_fields", frozenset())
    return ({f.name for f in dataclasses.fields(downloader.config)}
            - downloader._NON_SEARCH_FIELDS - retired)


def _fill_forwarded_fields(downloader):
    """Give every forwarded, currently-None field a value so it reaches asf.search().

    Only the parameter *names* are under test (bind() does not validate values),
    so a placeholder string is enough.
    """
    filled = set()
    for name in sorted(_forwarded_fields(downloader)):
        if getattr(downloader.config, name) is None:
            setattr(downloader.config, name, "placeholder")
            filled.add(name)
    return filled


@pytest.mark.parametrize("name", _asf_downloaders())
def test_default_search_sends_only_kwargs_asf_search_accepts(name, asf_calls, tmp_path):
    """A plain AOI + date search from each downloader reaches asf.search() on the
    first try. If this fails, a real `insarhub downloader -N <name> --AOI ...`
    search raises TypeError before returning a single scene."""
    from insarhub.core.registry import Downloader

    dl = Downloader.create(name, intersectsWith=AOI, start="2021-01-01",
                           end="2021-06-01", workdir=tmp_path)
    kwargs = _search(dl, asf_calls)

    assert kwargs["intersectsWith"].startswith("POLYGON"), "AOI must reach the query as WKT"
    assert not set(kwargs) & dl._NON_SEARCH_FIELDS


@pytest.mark.parametrize("name", _asf_downloaders())
def test_every_settable_search_field_is_an_asf_search_parameter(name, asf_calls, tmp_path):
    """Set every config field search() forwards (all of them at once) and run the
    search. If this fails, some field a user can set from the CLI (--<field>),
    the GUI settings form or a saved insarhub_config.json is passed to
    asf.search() under a name it rejects: either add it to the downloader's
    _NON_SEARCH_FIELDS or map it to a real asf_search parameter.

    (This is what caught stack_from_id: a config field asf_search has never
    accepted, forwarded verbatim by all five ASF downloaders.)"""
    from insarhub.core.registry import Downloader

    dl = Downloader.create(name, intersectsWith=AOI, workdir=tmp_path)
    filled = _fill_forwarded_fields(dl)
    kwargs = _search(dl, asf_calls)

    # frame may legitimately be renamed to asfFrame by _apply_asf_frame_compat.
    missing = {f for f in filled if f not in kwargs and not (f == "frame" and "asfFrame" in kwargs)}
    assert not missing, f"fields set but never sent: {sorted(missing)}"


def test_asf_search_rejects_bbox_keyword():
    """Documents the asf_search fact behind _NON_SEARCH_FIELDS and dis_scan():
    bbox is a valid ASFSearchOptions key but NOT a keyword of
    asf_search.search(), so AOIs must travel as intersectsWith. If asf_search
    ever starts accepting it, this fails and the premise needs revisiting."""
    import asf_search

    assert "bbox" not in inspect.signature(asf_search.search).parameters
    assert asf_search.ASFSearchOptions(bbox=AOI).bbox == AOI


@pytest.mark.parametrize("name", _asf_downloaders())
def test_no_shipped_downloader_config_has_a_bbox_field(name):
    """No downloader config declares a bbox field (intersectsWith replaced it in
    e17f27c). If a shipped config grows one, this fails -- and so does
    test_every_settable_search_field_is_an_asf_search_parameter unless bbox is
    excluded or translated to intersectsWith."""
    from insarhub.core.registry import Downloader

    cfg_cls = Downloader._registry[name].default_config
    assert "bbox" not in {f.name for f in dataclasses.fields(cfg_cls)}


# ── Retired fields and plain-text errors ─────────────────────────────────────

@pytest.mark.parametrize("name", _asf_downloaders())
def test_retired_fields_are_a_classvar_and_never_search_fields(name):
    """``_retired_fields`` is class metadata, not a config field, and every field
    it names is excluded from the query by construction. If the first check
    fails, the set became a dataclass field: it would be saved into
    insarhub_config.json, offered as a CLI flag and forwarded to asf.search().
    If the second fails, a retired field (stack_from_id) can reach asf.search()
    as an unknown keyword again whenever search()'s refusal is bypassed."""
    from insarhub.config import ASF_Base_Config
    from insarhub.core.registry import Downloader

    cls = Downloader._registry[name]
    for cfg_cls in (ASF_Base_Config, cls.default_config):
        assert "_retired_fields" not in {f.name for f in dataclasses.fields(cfg_cls)}, cfg_cls
    assert ASF_Base_Config._retired_fields, "sanity: no retired fields declared at all"
    assert ASF_Base_Config._retired_fields <= cls._NON_SEARCH_FIELDS, (
        sorted(ASF_Base_Config._retired_fields - cls._NON_SEARCH_FIELDS))
    assert cls.default_config._retired_fields <= cls._NON_SEARCH_FIELDS, (
        sorted(cls.default_config._retired_fields - cls._NON_SEARCH_FIELDS))


def _aoi_refusal(name, tmp_path):
    from insarhub.core.registry import Downloader
    return Downloader.create(name, intersectsWith=AOI, start="2021-01-01", end="2021-06-01",
                             stack_from_id="S1B_IW_SLC__1SDV_20200103T012546_20200103T012613"
                                           "_019646_02520B_305A",
                             workdir=tmp_path)


def _aoi_no_results(name, tmp_path):
    from insarhub.core.registry import Downloader
    return Downloader.create(name, intersectsWith=AOI, start="2021-01-01", end="2021-06-01",
                             workdir=tmp_path)


def _granule_no_results(name, tmp_path):
    from insarhub.core.registry import Downloader
    return Downloader.create(name, granule_names="S1A_IW_SLC__1SDV_NOT_A_REAL_GRANULE_0000",
                             workdir=tmp_path)


@pytest.mark.parametrize("make", [
    pytest.param(_aoi_refusal, id="retired-field-refusal"),
    pytest.param(_aoi_no_results, id="no-results"),
    pytest.param(_granule_no_results, id="granule-no-results"),
])
@pytest.mark.parametrize("name", _asf_downloaders())
def test_search_value_errors_carry_no_ansi_codes(name, make, tmp_path, monkeypatch):
    """Every ValueError search() raises is plain text. The CLI and the GUI job
    message show ``str(e)`` as-is, so a colour code in the exception text
    reaches the user as literal ``\\x1b[31m`` junk. If this fails, someone
    coloured the exception instead of the print() next to it."""
    install_fake_asf(monkeypatch)
    dl = make(name, tmp_path)

    with pytest.raises(ValueError) as raised:
        dl.search()

    assert "\x1b" not in str(raised.value), repr(str(raised.value))


# A hypothetical second retired field, retired the way the config comment says
# to: keep the dataclass field, add its name to _retired_fields.
from insarhub.config import S1_SLC_Config  # noqa: E402


@dataclasses.dataclass
class _ConfigWithSecondRetiredField(S1_SLC_Config):
    legacy_knob: str | None = None
    _retired_fields: ClassVar[frozenset[str]] = (
        S1_SLC_Config._retired_fields | {"legacy_knob"})


def _second_retired_downloader(tmp_path, **fields):
    from insarhub.core.registry import Downloader
    cfg = _ConfigWithSecondRetiredField(workdir=tmp_path, **fields)
    dl = Downloader.create("S1_SLC", config=cfg)
    assert type(dl.config) is _ConfigWithSecondRetiredField, "sanity: config class not kept"
    return dl


def test_second_retired_field_is_refused_on_an_aoi_search(tmp_path, monkeypatch):
    """Retiring a field is one line in ``_retired_fields``; search() then refuses
    it on an AOI search with the generic plain-text message, before any query.
    If this fails, the refusal is hard-wired to stack_from_id and the next
    retired field would again be forwarded to asf.search() (TypeError) or be
    silently ignored on a search the user meant to narrow."""
    rec = install_fake_asf(monkeypatch)
    dl = _second_retired_downloader(tmp_path, intersectsWith=AOI, start="2021-01-01",
                                    end="2021-06-01", legacy_knob="on")

    with pytest.raises(ValueError) as raised:
        dl.search()

    msg = str(raised.value)
    assert msg.startswith("legacy_knob is not supported (retired config field)."), msg
    assert "Remove legacy_knob from the config" in msg, msg
    assert "\x1b" not in msg, repr(msg)
    assert rec.calls == [] and rec.granule_calls == [] and rec.sleeps == []


def test_unset_retired_fields_never_reach_the_query(tmp_path, asf_calls):
    """With the retired fields unset, the AOI search runs and sends neither of
    them. If this fails, declaring a retired field broke ordinary searches, or a
    retired name leaked into the asf.search() kwargs."""
    dl = _second_retired_downloader(tmp_path, intersectsWith=AOI, start="2021-01-01",
                                    end="2021-06-01")

    kwargs = _search(dl, asf_calls)

    assert not set(kwargs) & _ConfigWithSecondRetiredField._retired_fields, sorted(kwargs)


def test_second_retired_field_is_warned_and_ignored_on_a_granule_search(tmp_path, monkeypatch,
                                                                       capsys):
    """On the granule-name path the same machinery warns once, naming every
    retired field that is set, and the exact-name lookup goes ahead. If this
    fails, the warning is hard-wired to stack_from_id, or a second retired field
    blocks (or duplicates the warning for) a granule search it cannot affect."""
    from insarhub.downloader.s1_slc import S1_SLC

    name = S1_SLC.granule_example
    rec = install_fake_asf(monkeypatch, granule_results=[fake_product(name)])
    dl = _second_retired_downloader(tmp_path, granule_names=name, legacy_knob="on",
                                    stack_from_id=name)
    capsys.readouterr()

    results = dl.search()

    warned = [l for l in capsys.readouterr().out.splitlines() if "retired" in l]
    assert len(warned) == 1, warned
    assert "legacy_knob" in warned[0] and "stack_from_id" in warned[0], warned
    assert "ignored" in warned[0], warned
    assert rec.granule_calls == [(([name],), {})]
    assert rec.calls == [] and rec.sleeps == []
    assert [p.properties["sceneName"] for g in results.values() for p in g] == [name]
