# Auswertung für das Paper

Erzeugt Table 2 und den Vergleich mit dem Optimum. SCOPE selbst importiert nichts aus diesem Ordner.

Einmalig, im Ordner `backend`:

```powershell
.\.venv\Scripts\python.exe -m pip install -r evaluation\requirements-eval.txt
```

Danach:

1. **`scenario.json` ausfüllen.** Alle Werte sind bisher Annahmen. Wenn die echten Werte drinstehen, `placeholder` auf `false` setzen.
2. **Eingaben einfrieren** (Propagation, Filterung, Aktivitäten):
   ```powershell
   .\.venv\Scripts\python.exe evaluation\freeze_inputs.py --source satos
   ```
   Ohne `--source satos` kommen Satelliten und Aktivitäten aus den lokalen Dateien, die Bodenstationen aus `scenario.json`. Es wird nur gelesen.
3. **Auswerten:**
   ```powershell
   .\.venv\Scripts\python.exe evaluation\run_evaluation.py
   ```

Speicherstände, Kapazität, Raten und Alpha/Exponent lassen sich ändern, ohne neu einzufrieren. Bei Zeitraum, Satelliten, Bodenstationen, Elevation oder Drag-Werten verlangt das Skript Schritt 2 erneut. Nach Änderungen am Propagator-Code müsst ihr selbst daran denken.

Mit `--source satos` gelten Koordinaten und Mindestelevation aus SatOS. Aus `scenario.json` zählen bei den Bodenstationen dann nur die Namen. Drag-Werte kommen ebenfalls aus SatOS (`mass`, `cross_section`, `drag_coefficient`), sonst gelten die aus `scenario.json`. Das Skript gibt aus, welche Werte es verwendet.

## Ergebnisse

- `results/table2.csv`: 3 Speicherkonfigurationen × 3 Strategien (D = Dauer, T = nutzbarer Downlink, U = Speicherdringlichkeit)
- `results/optimum.csv`: dieselben Läufe plus zwei exakte Optima (MILP)

Solange `placeholder` auf `true` steht, beginnen die Dateinamen mit `PLACEHOLDER_`.
