# MoleditPy ORCA Input Generator Pro

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.20726060.svg)](https://doi.org/10.5281/zenodo.20726060)
[![Tests](https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro/actions/workflows/tests.yml/badge.svg)](https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro/actions/workflows/tests.yml)
![Test Coverage](https://img.shields.io/badge/coverage->90%25-green)
[![MoleditPy](https://img.shields.io/badge/MoleditPy->=5.0.0-3577F7)](https://github.com/HiroYokoyama/python_molecular_editor)
[![GitHub tag](https://img.shields.io/github/v/tag/HiroYokoyama/moleditpy_orca_input_generator_pro?label=version)](https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro/tags)
[![GitHub Downloads](https://img.shields.io/github/downloads/HiroYokoyama/moleditpy_orca_input_generator_pro/total)](https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro/releases)

An advanced **ORCA Input Generator** plugin for **MoleditPy**, designed to streamline the creation of high-quality ORCA 4–7 calculation input files with a focus on usability, automation, and interactive 3D tools.

Repo: [https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro](https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro)

![main](img/main.png)
![builder](img/builder.png)
![constraints](img/constraints.png)

---

## Key Features

- **Comprehensive Keyword Builder** — tabbed GUI covering methods, job types, solvation, dispersion, TD-DFT, constraints, and all advanced options, with an ORCA version selector (7/6/5/4): keywords only some versions accept (e.g. `Grid5` for ORCA 4, `DEFGRID3` from ORCA 5, `GOAT` from ORCA 6) are greyed and labelled in the Search tab
- **Real-time Preview** — generated keyword line and full `.inp` file update instantly as you make changes
- **Round-trip Parsing** — open an existing `.inp` file and all settings are restored into the UI
- **Interactive Constraints & Scans** — click atoms in the MoleditPy 3D viewer to define distance/angle/dihedral constraints or coordinate scans
- **ONIOM (QM/QM2)** — two-layer subtractive ONIOM: pick the QM region in the 3D viewer (a click adds or removes a whole molecule or a single atom, as in Move Group / Move Selected Atoms), choose a built-in QM2 method (XTB, HF-3C, PM3, …) or a custom one, and the generator writes the `QM/...` keyword plus the `%qmmm` block (`QMATOMS`, `Charge_Total` / `Mult_Total`) for you
- **22 Block Templates** — one-click insertion of annotated `%block ... end` stubs for every major ORCA block
- **Job Manager Relay Tag** — tick a box to fill the `* xyzfile` filename with a configurable tag (`[prevfile:.xyz]` by default) instead of a literal filename; the Job Manager plugin resolves it to the real geometry from whichever job you pick when this input is submitted. The tag text is editable and can be saved as the default for new documents
- **Syntax Highlighting** — `.inp` files get colour-coded keywords, blocks, and resource headers
- **Session Persistence** — last-used settings are saved and restored between sessions
- **750+ automated tests** across all features

---

## Keyword Builder

The Keyword Builder dialog assembles the `!` keyword line (and the blocks
that belong with it) from eight tabs. Above the tabs sits the **ORCA
version selector** (ORCA 7 / 6 / 5 / 4, default 7): keywords only some
versions accept are greyed and labelled with their valid range in the
Search tab (e.g. `Grid5` ORCA 4 only, `DEFGRID3` from ORCA 5, `GOAT`
from ORCA 6, `COACH` from ORCA 7), and version-dependent controls
re-offer their options — the Grid combo offers `Grid4`–`Grid6` for
ORCA 4 and `defgrid1`–`3` from ORCA 5, and the PNO preset gains
`NormalPNO/2026` / `TightPNO/2026` for ORCA 7. The choice is remembered
between sessions and stored with each preset.

| Tab | Screenshot | Controls |
|-----|------------|----------|
| Job Type | <img src="img/tab-job-type.png" width="320"> | Job task (Opt, Freq, OptTS, IRC, NEB, GOAT, …), NEB variant, SCF convergence thresholds, optimization and frequency options |
| Method/Basis | <img src="img/tab-method-basis.png" width="320"> | Method type and name, basis set, auxiliary (RI) and CABS (F12) basis sets |
| Solvation/Dispersion | <img src="img/tab-solvation-dispersion.png" width="320"> | Implicit solvation model (CPCM, SMD, ALPB) and solvent, dispersion correction (D2, D3BJ, D3Zero, D4, NL) |
| TD-DFT | <img src="img/tab-td-dft.png" width="320"> | Excited-state roots, triplet states, TDA, target root (IRoot) |
| Constraints/Scan | <img src="img/tab-constraints-scan.png" width="320"> | Distance/angle/dihedral constraints and coordinate scans, picked in the 3D viewer |
| Advanced | <img src="img/tab-advanced.png" width="320"> | RIJCOSX, integration grid, relativistic Hamiltonian, PNO preset, population analysis, properties, print level, frozen core, broken symmetry, initial guess / MOREAD |
| Blocks | <img src="img/tab-blocks.png" width="320"> | %-block templates (%scf, %geom, %tddft, %docker, …) appended into editable Pre-Coord / Post-Coord text boxes, synced with the main dialog; templates greyed by ORCA version and also searchable from the Search tab |
| Search | <img src="img/tab-search.png" width="320"> | Full keyword catalog (methods, basis sets, job types, …) with text/category filtering; Apply writes the keyword into the matching control or the route |

---

## Loading existing inputs

`.inp` files are registered with MoleditPy's file-opener registry and
drag-and-drop handlers (priority 100). Open them through the generated File > Import
entry, launch MoleditPy with an input path, or drop a file onto the main window.
Drops open the generator after the native drop event finishes; unrelated input
formats and binary files are declined.

Use **File > Import > ORCA Input...** (also available
without a molecule loaded), or **Load Input File...** in the generator.
ORCA `.inp` files are displayed verbatim in the editable
Preview. Supported Job 1 conditions are recovered into the form, including
resources, keywords, charge and multiplicity. Cartesian and ordinary Z-matrix
coordinates can be displayed in 3D; ORCA external XYZ paths resolve relative to
the input file. Unsupported syntax is retained as text with an explanatory
notice. Additional jobs, custom blocks and unknown commands remain in Preview.

Imported or directly edited text takes priority over generated settings.
While that text is authoritative, the form is read-only. **Recover Conditions
from Text** updates the recovered fields and structure without regenerating
the input. **Reset/Refresh Preview** explicitly returns to generation from
the recovered settings and current structure; it can discard commands that
the form cannot represent.

Project files store a single optional `input_text` string only when Preview
differs from the generated snapshot, or imported charge/spin cannot be
reconstructed from the displayed coordinate-only molecule. Direct edits and complex imported text
therefore survive a `.pmeprj` save/reopen. Normal generation, reverting to the
generated text and Reset/Refresh omit this extra field. Loading and editing do
not write the source input file; saving requires Save or Ctrl+S.

Generated charge/multiplicity selections are retained with the molecule's
charge signature, so changing the molecule invalidates stale selections.
External XYZ filenames and resource values outside the initial form ranges
also survive project reopening. Restoring saved input text preserves the
project molecule; only explicit input import or Recover Conditions replaces
its structure. Input export stages the complete text before replacing an
existing file, keeping the previous file if writing fails.

Automatic file references chosen by Save As survive project reopening
without storing an extra full-text copy. Out-of-range resource, charge and
spin integers remain in authoritative input text without being passed to Qt
widgets that cannot represent them.

If an input editor remains open after the host resets its document, its
unsaved text is retained in a detached editor. It cannot modify the next
project's molecule or saved input; opening the generator creates a separate
editor for the new project.

---

## Job Types

| Job | ORCA keyword |
|-----|-------------|
| Single Point | *(default)* |
| Geometry Optimisation | `Opt` |
| Optimise hydrogens only | `OptH` |
| Optimise hydrogens only (L-BFGS) | `L-OptH` (search catalog) |
| Frequency | `Freq` |
| Opt + Freq | `Opt Freq` |
| Gradient (SP + forces) | `EnGrad` |
| Numerical Gradient | `NumGrad` |
| Transition State | `OptTS` |
| IRC | `IRC` |
| NMR | `NMR` |
| Vibronic Absorption | `ESD(ABS)` |
| Vibronic Fluorescence | `ESD(FLUOR)` |
| Gradient (general) | `Gradient` |

---

## Supported Methods

### DFT
- **GGA**: BLYP, BP86, PBE, revPBE, OLYP, …
- **Hybrid**: B3LYP, PBE0, TPSSh, B3PW91, CAM-B3LYP, ωB97X-D3, M062X, …
- **Meta-GGA / meta-Hybrid**: TPSS, M06L, r2SCAN, …
- **Double Hybrid**: B2PLYP, RI-B2PLYP, PWPB95, …
- **3c composites**: B97-3c, r2SCAN-3c, HF-3c

### Wavefunction
- HF, MP2, RI-MP2
- CCSD, CCSD(T)
- DLPNO-MP2, DLPNO-CCSD(T), DLPNO-CCSD(T1)
- DLPNO-CCSD(T)-F12 with CABS basis
- CASSCF, NEVPT2, MRCI, MR-MP2

### Relativistic
- ZORA, IORA, DKH2, X2C (via `%rel` block)

### PNO Control
- LoosePNO / NormalPNO / TightPNO

---

## Basis Sets & Auxiliary Bases

- def2-SV(P), def2-SVP, def2-TZVP, def2-TZVPP, def2-QZVPP
- cc-pVDZ/TZ/QZ, aug-cc-pVDZ/TZ, cc-pVDZ-F12, cc-pVTZ-F12
- Pople 6-31G(d), 6-311+G(d,p), …
- Aux: Def2/J, Def2/JK, cc-pVDZ-F12-CABS, cc-pVTZ-F12-CABS
- Custom MOREAD (MO file path parsed from/to route)

---

## SCF Options

| Feature | Details |
|---------|---------|
| Convergence threshold | SloppySCF → ExtremeSCF |
| Damping | SlowConv, VerySlowConv |
| Initial guess | Default / PModel / Hueckel / HCore / PAtom / MOREAD |
| RI approximation | RIJCOSX, RI |
| Broken-symmetry DFT | UKS + `%scf BrokenSym n,m end` |

---

## Properties

| Property | Keyword |
|----------|---------|
| Natural Bond Orbital | NBO |
| Natural Population Analysis | NPA |
| ChElPG charges | ChElPG |
| Hirshfeld / CM5 charges | Hirshfeld |
| Uncoupled MOs | UCO |
| Natural UHF orbitals | UNO |
| Fractional occupation density | FOD |
| Polarizability | `%elprop Polar true` |
| Hyperpolarizability | `%elprop Hyperpol true` |
| EPR g-tensor | `%eprnmr GTensor true` |
| Zero-field splitting | `%eprnmr DTensor ssandso` |
| Spin-orbit coupling integrals | RI-SOMF(1X) |
| No RI in properties | NoRI |
| FrozenCore / NoFrozenCore | FrozenCore / NoFrozenCore |
| Print level | LargePrint / MiniPrint / PrintBasis |
| File retention | KeepDens / KeepInts |

---

## TD-DFT

- Number of roots, target root (IRoot)
- Triplet states toggle
- Tamm-Dancoff Approximation (TDA)
- VCD (`doVCD true`) and ROA (`doROA true`) via `%freq` block

---

## Solvation & Dispersion

- **Implicit solvation**: CPCM, SMD (with solvent selection)
- **Dispersion corrections**: D2, D3BJ, D3Zero, D4, NL

---

## Block Templates

One-click insertion of annotated templates for 38 ORCA blocks and block-like settings:

`%output` · `%eprnmr` · `%scf` · `%geom` · `%elprop` · `%plots` · `%tddft` · `%cis` · `%rocis` · `%mrci` · `%casscf` · `%mdci` · `%neb` · `%md` · `%irc` · `%dhs` · `%goat` · `%docker` · `%solvator` · `%compound` · `%basis` · `%cpcm` · `%moist` · `%rel` · `%mp2` · `%method` (GPU) · DefGrid2 · `%frag` · `%freq` · `%vpt2` · `%loc` · `%esd` · `%nbo` · `%eda` · `%symmetry` · `%xtb` · `%mecp` · `%conical`

Each template includes inline comments explaining every sub-keyword and common options.

---

## Interactive Constraints & Scans

1. Open the **Constraints/Scan** tab in the Keyword Builder.
2. Click atoms in the MoleditPy 3D viewer:
   - **1 atom** → position constraint
   - **2 atoms** → distance constraint/scan
   - **3 atoms** → angle constraint/scan
   - **4 atoms** → dihedral constraint/scan
3. Selected atoms are highlighted with labels in the 3D scene.
4. Click **Add Constraint** to insert into the table.
5. Check the **Scan?** column and set Start/End/Steps to run a coordinate scan.

The plugin generates the correct `%geom Constraints ... end` and `%geom Scan ... end` blocks automatically.

---

## Installation

1. Ensure MoleditPy is installed.
2. Download the plugin from the [MoleditPy Plugin Explorer](https://hiroyokoyama.github.io/moleditpy-plugins/explorer/?n=ORCA+Input+Generator+Pro) into your MoleditPy plugins directory.
3. Restart MoleditPy — **ORCA Input Generator Pro** will appear in the Plugins menu.

---

## Usage

1. Open a molecule in MoleditPy.
2. Launch **ORCA Input Generator Pro** from the Plugins menu.
3. Configure your calculation in the tabbed settings panel.
4. Review the **Input Preview** on the left — it updates in real time.
5. Click **Save ORCA Input File…** to write the `.inp` file.

To load an existing input file: use **Open…** and all settings will be restored from the file.

---

## Dependencies

- **PySide6** — graphical interface
- **RDKit** — molecular geometry and property handling
- **NumPy** — coordinate calculations

---

## License & Disclaimer

Licensed under the GNU Lesser General Public License v3.0 — see [LICENSE](LICENSE) for details.
Provided *as is* without warranty. Users are responsible for validating outputs before use in publications or production workflows. Please [open an issue](https://github.com/HiroYokoyama/moleditpy_orca_input_generator_pro/issues) if you find a bug.

## Licensing scope

First-party code in this migration is LGPL-3.0-or-later. See [LICENSE](LICENSE), [COPYING](COPYING) and [dependency/provenance terms](LICENSING.md). Third-party components and historical releases retain their own terms.
