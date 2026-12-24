"""Regression tests: horizontal bar data value labels visibility (R124/R126)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_JS = ROOT / "backend/assets/echarts/lytrize_adapter.js"


class TestHorizontalBarLabelsR124(unittest.TestCase):
    def test_adapter_uses_orientation_aware_label_slot(self):
        src = ADAPTER_JS.read_text(encoding="utf-8")
        self.assertIn("var minLabelSlot = horizontal ? 9 : 46;", src)
        self.assertIn("var tightHorizLabel = horizontal && slotPx < effLblSize + 2;", src)
        self.assertIn("slotPx < minLabelSlot", src)

    def test_21_horizontal_bars_all_display_value_labels(self):
        cities = [f"City{i}" for i in range(21)]
        vals = [round(23.32 - i * 0.78, 2) for i in range(21)]
        model = {
            "schema_version": 1,
            "kind": "chart",
            "chart_type": "categorical",
            "title": "Mean max_temp_c by city",
            "data": {
                "categories": cities,
                "series": [{"name": "max_temp_c", "type": "bar", "values": [[c, v] for c, v in zip(cities, vals)]}],
            },
            "display": {
                "orientation": "horizontal",
                "labels": {"show": True, "position": "outside", "font_size": 11},
                "typography": {"value_label_size": 11},
            },
            "recipe": {
                "layout": {"show_value_labels": True, "label_position": "outside"},
                "typography": {"value_label_size": 11},
            },
        }
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const code = fs.readFileSync({json.dumps(str(ADAPTER_JS))}, 'utf8');
        const sandbox = {{ console, Math, Number, String, Array, Object, Boolean, JSON, isFinite, isNaN, parseFloat, parseInt, RegExp, Date }};
        sandbox.window = sandbox;
        sandbox.globalThis = sandbox;
        vm.createContext(sandbox);
        vm.runInContext(code, sandbox);
        const results = [300, 320, 340, 360, 420].map((h) => {{
          const opt = sandbox.LytrizeEChartsAdapter.buildOption({json.dumps(model)}, 900, h);
          const s = opt.series[0];
          const out = s.data.map((d, i) => s.label.formatter({{ dataIndex: i, value: Array.isArray(d) ? d : (d && typeof d === 'object' ? d.value : d) }}));
          return {{ h, show: s.label.show, position: s.label.position, fontSize: s.label.fontSize, count: out.length, nonEmpty: out.filter(x => x !== '').length }};
        }});
        console.log(JSON.stringify(results));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        for res in json.loads(proc.stdout.strip()):
            self.assertTrue(res["show"], res)
            self.assertEqual(res["position"], "right", res)
            self.assertEqual(res["count"], 21, res)
            self.assertEqual(res["nonEmpty"], 21, f"Expected all 21 labels visible at h={res['h']}, got {res}")


if __name__ == "__main__":
    unittest.main()
