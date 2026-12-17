import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest


class VehicleMileageSyncTests(unittest.TestCase):
    def test_successful_refresh_removes_references_no_longer_confirmed_by_the_server(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js required for mileage synchronization behavior tests")
        for template in ("new_task.html", "disaster_task.html"):
            source = (Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包/templates" / template).read_text(encoding="utf-8")
            callback = re.search(r"startVehicleMileageSync\(data\s*=>\s*\{(.*?)\n\s*\}\);", source, re.S).group(1)
            harness = """
const assert = require('assert');
const lastVehicleMileages = {failed: '35477'}, lastVehicleMileageTimes = {failed: '202610241336'};
const vehicleMileageHintHistory = {failed: [{time:'202610241336', mileage:'35477'}]};
const list = {querySelectorAll: () => []};
function updateLastMileageHints() {} function updateLastMileageHint() {}
const data = {mileages:{saved:'25449'}, times:{saved:'202610241336'}, history:{saved:[]}};
""" + callback + """
assert.deepEqual(lastVehicleMileages, data.mileages);
assert.deepEqual(lastVehicleMileageTimes, data.times);
"""
            if template == "new_task.html":
                harness += "assert.deepEqual(vehicleMileageHintHistory, data.history);"
            with self.subTest(template=template):
                result = subprocess.run([node, "-e", harness], text=True, encoding="utf-8", capture_output=True, timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)

    def test_entry_flags_only_the_selected_vehicles_adjacent_prior_readings(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js required for mileage hints")
        root = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"
        shared = (root / "static/task-entry-mileages.js").read_text(encoding="utf-8")
        for name in ("new_task", "disaster_task"):
            source = (root / f"templates/{name}.html").read_text(encoding="utf-8")
            fn = source[source.index("function updateLastMileageHint("):]
            fn = fn[:fn.index("\n", fn.index("\n    }" if name == "new_task" else "\n  }") + 1)]
            harness = """
const assert = require('node:assert/strict');
const window = {}, panel = {hidden:true}, hint = {textContent:'', closest:()=>panel,
  classList:{toggle:(name,active)=>{hint.warning=active;}}};
const lastVehicleMileages = {A:'7854', B:'8790'};
const vehicleMileageHintHistory = {A:[{time:'202610240955',mileage:'7854'},
  {time:'202610240905',mileage:'8744'}], B:[{time:'202610241000',mileage:'8790'}]};
let car='A', time='1604';
const document = {querySelector(selector) {
  if(selector.includes('data-last-mileage')) return hint;
  return {value:selector.includes('case_date')?'2026/10/24':selector.includes('case_time')?time:car};
}};
const form = document, card = document;
""" + shared + fn + """
const update = () => updateLastMileageHint(""" + ("'vehicle_2'" if name == "new_task" else "card") + """);
update();
assert.match(hint.textContent,/倒退 890 公里/);
for (const expected of ['09:05', '09:55', '8744', '7854', 'PPE']) assert.ok(hint.textContent.includes(expected));
assert.equal(hint.warning, true);
assert.equal(panel.hidden, false);
time='0955'; update(); assert.doesNotMatch(hint.textContent,/倒退/);
time='1604'; car='B'; update(); assert.doesNotMatch(hint.textContent,/倒退/);
assert.equal(hint.warning, false);
car='A'; vehicleMileageHintHistory.A[0].mileage='8744'; update();
assert.doesNotMatch(hint.textContent,/倒退/);
vehicleMileageHintHistory.A[0]={time:'202610240905',mileage:'7800'};
update(); assert.doesNotMatch(hint.textContent,/倒退/);
vehicleMileageHintHistory.A = []; update(); assert.doesNotMatch(hint.textContent,/倒退/);
"""
            with self.subTest(name=name):
                result = subprocess.run([node, "-"], input=harness, text=True, capture_output=True,
                                        encoding="utf-8", timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)

    def test_visible_polling_focus_dedup_and_failures_preserve_last_reference(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js required for mileage synchronization behavior tests")
        source = (Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包/static/task-entry-mileages.js").read_text(encoding="utf-8")
        script = r"""
const source = require('fs').readFileSync(0, 'utf8'), assert = require('assert');
const windowHandlers = {}, documentHandlers = {}, intervals = [], requests = [], updates = [];
let resolveRequest;
const document = {visibilityState: 'visible', addEventListener: (name, fn) => documentHandlers[name] = fn};
const window = {setTimeout: () => 1, clearTimeout: () => {}, setInterval: (fn, ms) => intervals.push({fn, ms}),
  addEventListener: (name, fn) => windowHandlers[name] = fn};
const fetch = (...args) => {requests.push(args); return new Promise(resolve => {resolveRequest = resolve;});};
require('vm').runInNewContext(source, {window, document, fetch, AbortController});
async function finish(response) {resolveRequest(response); await new Promise(resolve => setImmediate(resolve));}
(async () => {
  window.startVehicleMileageSync(data => updates.push(data));
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], '/api/vehicle-mileages');
  assert.equal(requests[0][1].cache, 'no-store');
  assert.equal(requests[0][1].method, undefined);
  windowHandlers.focus();
  assert.equal(requests.length, 1);
  await finish({ok: true, json: async () => ({mileages: {car: '4886'}, times: {}, history: {}})});
  document.visibilityState = 'hidden';
  await documentHandlers.visibilitychange();
  assert.equal(requests.length, 1);
  document.visibilityState = 'visible';
  documentHandlers.visibilitychange();
  await finish({ok: false});
  assert.equal(updates.length, 1);
  intervals[0].fn();
  await finish({ok: true, json: async () => ({mileages: {car: '4919'}, times: {}, history: {}})});
  assert.equal(updates[1].mileages.car, '4919');
  assert.equal(intervals[0].ms, 30000);
  process.stdout.write('ok');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run([node, "-e", script], input=source, text=True, encoding="utf-8",
                                capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
