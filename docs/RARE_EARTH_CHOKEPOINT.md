# Rare-earth / permanent-magnet chokepoint — research map

Researched 2026-08-05 (16 agents, web-sourced, load-bearing claims fact-checked
independently). Written to configure catalyst detection in AlphaLabs.

**NOT INVESTMENT ADVICE.** Nothing here is a recommendation to buy or sell.
This is a structural map of where the physical bottleneck sits, which listed
entities sit at each stage, and which of them are mechanically usable by an
automated system. The engine scores; the gates gate; a human approves.

## The prompt, checked

The originating claim — that the President said to "get into magnets" — is
**real and verifiable**: at the Pennsylvania Defense & Innovation Summit
(U.S. Army War College, Carlisle PA, 2026-07-15) Trump told an audience of
defense and finance executives *"Do magnets, OK? I'll tell you how to make
money. Do magnets."* Reported by AP-derived wire coverage and multiple
outlets.

The accompanying commentary — that **actuators for robotics** are the real
bottleneck — is analyst opinion, and it is **off by one node**. Every
supply-chain source converges on the midstream, not actuator assembly.

## Where the bottleneck actually is

Two distinct chokepoints, at different layers:

**Materials layer** (the binding one), hardest first:

1. **Heavy rare-earth separation (Dy/Tb) — ~98–99% China.** The hardest
   single node in the chain. Lynas Malaysia is essentially the only
   commercial non-China source. Dy/Tb matter specifically for
   high-temperature motor magnets.
2. **Metallization (oxide → metal → alloy)** — the least visible and most
   under-modeled node. Non-China planned metal/alloy capacity was ~18 kt
   REO-basis in early 2026; one flagship Western electrolysis operation was
   producing in the hundreds of kilograms. Most "mine-to-magnet" stories
   quietly route through China here.
3. Light-REE separation — ~91% China.
4. Magnet sintering — ~90–94% China. Heavily funded and highly visible, but
   downstream of 1–3: Western sintering without domestic metal is a
   re-export of Chinese inputs.
5. **Meta-chokepoint: China export-controls the MACHINES** — vacuum sintering
   furnaces, jet mills, strip casters, magnetic-field presses. This is why
   capital alone does not compress the timeline.

Mining is *not* the constraint (China ~69% of 2025 mine production, US ~13%,
Australia ~7% — USGS MCS 2026).

**Robot layer** (a separate trade): the actuator constraint is precision
**strain-wave / harmonic reducers**, dominated by Harmonic Drive (6324.T,
Tokyo) with Nabtesco (6268.T) in cycloidal. Different names, different
catalysts. Magnets are not what binds first in an actuator.

## Policy state (as of 2026-08-05)

- **Enacted, most under-covered:** EO 14415 (2026-07-20) curtails DoD waiver
  authority for critical materials from covered nations starting 2027-01-01
  and mandates supply-chain mapping to raw-material origin — a demand-side
  mandate on primes.
- **Section 232 tariffs on magnets are NOT enacted.** Proclamation 11001
  (2026-01-15) found a national-security threat but imposed zero tariffs,
  ordering negotiations with a report due 2026-07-13. No public evidence that
  report produced a remedy — an open, unresolved catalyst window.
- **Section 301** put a 25% tariff on Chinese permanent magnets live from
  2026-01-01.
- **Price floors bifurcated.** Economy-wide floors were abandoned (Reuters,
  2026-01-29, citing lack of congressional funding authority) while
  deal-specific $110/kg NdPr floors persist (MP Materials template; a reset
  Lynas arrangement reported). *Do not treat "price floor" as one binary.*
- **China escalation:** MOFCOM added 10 US entities including MP Materials
  and USA Rare Earth to its export-control list (2026-06-22). The Nov-2025
  truce suspension expires **2026-11-10** — the single highest-salience
  scheduled date on this board. The April-2025 licensing regime was never
  suspended.

## Three structural facts that shape detection

1. **The purest node is untradeable.** Vulcan Elements, Noveon Magnetics,
   e-VAC, Phoenix Tailings, Niron are all **private**. A magnet headline has
   no clean listed proxy at the magnet-manufacturing node, so flow spills
   into adjacent liquid names as sentiment overflow, not fundamental
   exposure. The engine will mis-attribute this by construction.
2. **The catalyst is politically contaminated.** The "do magnets" remark came
   weeks after reporting that a White House adviser pushed a $620M Pentagon
   loan to a startup in which the President's son's fund held a stake.
   Scandal prints and policy prints look nearly identical to a keyword
   classifier and move price in opposite directions — hence the dedicated
   investigation/conflict-of-interest keyword class.
3. **Dilution is the base rate, not a tail risk.** Pre-revenue names fund via
   S-3 shelf → 424B5 takedown, often within days of a positive catalyst. The
   engine already scores 424B5 (−1.6), S-3 (−1.4), offering (−1.7) bearish,
   which is the correct instinct for this sector.

**China policy moves the sector; US awards move one name.** The 2025-10-09
export-control announcement moved the complex 9–55% in a day — larger and
broader than any US award.

## Listed-entity map (monitoring only; verify against a live security master)

Usable by this system (US-listed, liquid enough for a reliable IEX snapshot):

| Ticker | Stage | Note |
|---|---|---|
| MP | Mine + magnet buildout | The template deal; also a Chinese export-control target, so headline flow is two-sided |
| USAR | Heavy-REE mine-to-magnet | Pre-revenue; also on China's list |
| UUUU | Separation + metallization | Loan conditional, not drawn |
| CRML | Sector high-beta proxy | Moved +55% on 2025-10-09; float mechanics amplify |
| NB | Pre-revenue project | First production late 2029 |
| REMX | ETF | Liquid but **mislabeled — mostly lithium** |
| RRX, ALNT, MOG.A | Actuator layer | Robotics is a small share of revenue; ALNT/MOG.A are thin (<220k ADV) |

Explicitly excluded as thematic mislabels: **IDR** (gold miner with an REE
press release), **TROX** (titanium feedstock), **UAMY** (antimony is neither
a rare earth nor a magnet input — do not let "critical minerals" keyword
matching collapse these together).

Genuinely exposed but **not automatable**: Lynas (LYSCF, ~710 shares/day),
Shin-Etsu (SHECY, 3,845), TDK (TTDKY, 6,871), Neo (NOPMF, 8,485) — Alpaca
does not support OTC, and IEX-only snapshots are unreliable at these
volumes. Harmonic Drive (6324.T) and ULVAC (6728.T, the sintering-furnace
chokepoint and arguably the highest-information name in the chain) have no
usable US line at all.

## What this means for the engine

The theme is wired (`rare_earth` in TICKER_THEME/THEME_PHASE) and the
vocabulary is in CATALYST_KEYWORDS, weighted so that contractual and
quantitative language scores (offtake, price floor, first production,
qualification, tonnage) while aspirational language (MOU, LOI, "exploring",
"positioned to benefit") does not. Detection is the goal; the existing gates
decide what becomes a paper idea, and option/approval rules are unchanged.

**Known limitation:** keyword bias is global in this engine, so a Chinese
export restriction reads bullish for everything, when it is only bullish for
producers and bearish for consumers (robot/EV makers). Per-ticker
conditioning would be the fix if this theme proves worth the complexity.
