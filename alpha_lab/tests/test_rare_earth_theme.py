"""Rare-earth / magnet chokepoint detection (research: docs/RARE_EARTH_CHOKEPOINT.md).

The contracts worth pinning are the DISCRIMINATIONS — the places where a naive
keyword classifier would get this theme exactly backwards:

  * a scandal print and a policy print look nearly identical in wording but
    must score opposite directions;
  * aspirational language (MOU, "exploring") must NOT score like a binding
    contract, because this sector runs on press releases;
  * dilution follows catalysts here as a base rate, not a tail risk;
  * the theme map must not swallow adjacent-but-unrelated commodities.
"""
from __future__ import annotations

from alpha_lab.catalysts import score_catalyst
from alpha_lab.scoring_engine import TICKER_THEME, THEME_PHASE, narrative_inputs_for_ticker


def scored(headline: str, ticker: str = "MP") -> dict:
    return score_catalyst({"ticker": ticker, "headline": headline,
                           "summary": "", "source": "test"})


# ─── theme wiring ────────────────────────────────────────────────────────────

def test_chokepoint_names_resolve_to_the_rare_earth_theme():
    for ticker in ("MP", "USAR", "UUUU", "CRML", "NB", "REMX"):
        assert TICKER_THEME[ticker] == "rare_earth", ticker
        assert narrative_inputs_for_ticker(ticker).theme == "rare_earth"
    assert "rare_earth" in THEME_PHASE          # phase must exist or scoring drops it


def test_actuator_layer_is_robotics_not_rare_earth():
    """Two separate chokepoints: magnets (materials) vs precision reducers."""
    for ticker in ("RRX", "ALNT", "MOG.A"):
        assert TICKER_THEME[ticker] == "robotics", ticker


def test_thematic_mislabels_stay_out_of_the_theme():
    """IDR is a gold miner, TROX is titanium feedstock, UAMY is antimony —
    none are rare-earth or magnet-input exposure, however often retail
    screeners group them under 'critical minerals'."""
    for ticker in ("IDR", "TROX", "UAMY"):
        assert TICKER_THEME.get(ticker) != "rare_earth", ticker


# ─── the discriminations that matter ─────────────────────────────────────────

def test_binding_contract_outscores_aspirational_language():
    """This sector runs on press releases; only contractual/quantitative
    language should move the score."""
    binding = scored("MP Materials signs binding offtake agreement with $110/kg price floor")
    aspirational = scored("USA Rare Earth signs MOU exploring strategic partnership", "USAR")
    assert binding["direction"] == "bullish"
    assert binding["catalyst_score"] > aspirational["catalyst_score"] + 20
    assert aspirational["direction"] == "neutral"      # not boosted


def test_scandal_and_policy_prints_score_opposite_directions():
    """The contamination guard: magnet policy headlines in 2026 run alongside
    conflict-of-interest reporting, and the two move price opposite ways."""
    policy = scored("Pentagon awards DPA Title III funding for domestic magnet production")
    scandal = scored("Congressional inquiry opens into Pentagon magnet loan conflict of interest")
    assert policy["direction"] == "bullish"
    assert scandal["direction"] == "bearish"


def test_china_export_action_is_detected_as_high_salience():
    """China policy historically moved the complex far harder than US awards."""
    china = scored("China announces new export control on heavy rare earth shipments", "USAR")
    assert china["direction"] == "bullish"             # signed for producers
    assert china["catalyst_score"] > 50


def test_dilution_still_reads_bearish_after_a_catalyst():
    """Base rate in this sector: S-3 shelf -> 424B5 takedown within days of
    good news. The follow-on must not inherit the catalyst's optimism."""
    for headline in (
        "Critical Metals announces $50M registered direct offering",
        "REalloys files 424B5 offering prospectus",
        "NioCorp files S-3 shelf registration",
    ):
        assert scored(headline, "CRML")["direction"] == "bearish", headline


def test_heavy_rare_earth_terms_register():
    """Dy/Tb separation is the hardest node — headlines naming it are the
    highest-information ones in the chain."""
    for term in ("dysprosium", "terbium", "metallization", "separation facility"):
        result = scored(f"Company announces {term} capacity milestone")
        assert result["catalyst_score"] > 50, term


# ─── watchlist coverage contracts (50-symbol expansion) ──────────────────────

def test_every_scanned_symbol_has_a_theme():
    """An unmapped ticker resolves to theme 'none' -> phase 'fading', which
    silently penalizes its narrative score. Scanning a symbol the engine
    cannot contextualize is worse than not scanning it."""
    import os
    watchlist = [s.strip().upper() for s in
                 os.getenv("CATALYST_WATCHLIST", "").split(",") if s.strip()]
    if not watchlist:                      # env not loaded in this run
        return
    unmapped = [t for t in watchlist if t not in TICKER_THEME]
    assert not unmapped, f"watchlist symbols missing a TICKER_THEME entry: {unmapped}"


def test_rotation_covers_the_whole_watchlist_not_just_the_head():
    """Providers cap symbols per poll. Truncating leaves the tail permanently
    dark; rotating sweeps everything over a few cycles."""
    from alpha_lab.live_sources import rotating_window
    symbols = [f"S{i}" for i in range(50)]
    seen = set()
    for _ in range(5):                      # 5 polls at 10/poll
        seen.update(rotating_window(symbols, 10, "test-provider"))
    assert seen == set(symbols)

    # a limit at or above the list returns everything and never rotates
    assert rotating_window(symbols, 50, "k2") == symbols
    assert rotating_window(symbols, 99, "k3") == symbols
