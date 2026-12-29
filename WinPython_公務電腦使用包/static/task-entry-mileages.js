(function () {
  "use strict";
  // The API returns newest first. Use only records before this case, including on backfills.
  function showMileageHistoryWarning(hint, history, caseStamp) {
    const cutoff = /^\d{12}$/.test(caseStamp) ? caseStamp : "";
    const readings = Array.isArray(history) ? history.filter(row => row && (!cutoff || row.time < cutoff)) : [];
    const [latest, previous, older] = readings;
    const valid = row => row && /^\d{12}$/.test(row.time) && /^\d{1,12}$/.test(row.mileage);
    const reversed = Boolean(valid(latest) && valid(previous) && latest.time > previous.time &&
      previous.time !== older?.time && Number(latest.mileage) < Number(previous.mileage));
    hint.classList.toggle("is-mileage-warning", reversed);
    const panel = hint.closest(".mileage-hint-panel");
    if (panel && reversed) panel.hidden = false;
    if (!reversed) return false;
    const format = ({time, mileage}) =>
      `${time.slice(4, 6)}/${time.slice(6, 8)} ${time.slice(8, 10)}:${time.slice(10)} · ${mileage} 公里`;
    const drop = Number(previous.mileage) - Number(latest.mileage);
    hint.textContent = `同步紀錄顯示里程倒退 ${drop} 公里。\n前筆　${format(previous)}\n後筆　${format(latest)}\n請核對 PPE 車號、時間和儀表里程。`;
    return true;
  }

  // Keep each result on its own control. Cloning a disaster card must not copy a query.
  const results = new WeakMap();
  window.showMileageReference = function (hint, vehicle, history, caseStamp, mileage) {
    const button = hint.parentElement?.querySelector("[data-read-mileage]");
    const feedback = hint.parentElement?.querySelector(".mileage-feedback");
    if (button) {
      button.disabled = !vehicle;
      if (results.get(button)?.vehicle !== vehicle) results.delete(button);
    }
    const result = results.get(button);
    const checked = result?.mileage ? `PPE 最新登打里程 ${result.mileage} 公里（${result.time} 查詢）` : "";
    if (feedback) {
      feedback.textContent = result?.error || "";
      feedback.classList.toggle("is-error", Boolean(result?.error));
    }
    hint.classList.remove?.("is-mileage-current");
    if (showMileageHistoryWarning(hint, history, caseStamp)) {
      if (checked) feedback.textContent = checked;
      return true;
    }
    if (/^\d{12}$/.test(caseStamp) && history.some(row => row.time > caseStamp)) {
      const previous = history.find(row => row.time < caseStamp);
      hint.textContent = `前一件案件結束里程：${previous ? previous.mileage : '尚無紀錄，登打時查詢里程系統'}（最近同步參考，非即時官網資料）`;
      if (checked) feedback.textContent = checked;
      return true;
    }
    if (!checked) return false;
    if (result.mileage !== mileage) {
      feedback.textContent = checked;
      return false;
    }
    hint.textContent = checked;
    hint.classList.add("is-mileage-current");
    return true;
  };

  async function readMileage(button, vehicle, onUpdate) {
    const dialog = document.createElement("dialog");
    dialog.className = "mileage-dialog";
    dialog.setAttribute("aria-labelledby", "mileage-dialog-title");
    dialog.innerHTML = '<strong id="mileage-dialog-title">正在讀取目前里程</strong><p></p>' +
      '<progress aria-label="查詢中"></progress><div role="status"></div>';
    dialog.querySelector("p").textContent = `${vehicle} · 正在連線至車輛里程系統`;
    dialog.addEventListener("cancel", event => event.preventDefault());
    document.body.append(dialog);
    const feedback = button.parentElement.querySelector(".mileage-feedback");
    const start = Date.now();
    const controller = new AbortController();
    const options = {cache: "no-store", signal: controller.signal};
    const timeout = window.setTimeout(() => controller.abort(), 60000);
    const tick = () => {
      dialog.querySelector("[role=status]").textContent = `已等待 ${Math.floor((Date.now() - start) / 1000)} 秒`;
    };
    const timer = window.setInterval(tick, 1000);
    let error = "里程查詢連線失敗，請稍後再試。";
    try {
      dialog.showModal();
      tick();
      feedback.textContent = "";
      const service = button.form.id === "disaster-form" ? "disaster" : "ems";
      const response = await fetch("/api/vehicle-mileages/query", {
        ...options, method: "POST", body: new URLSearchParams({service_type: service, vehicle})
      });
      const command = await response.json();
      if (!response.ok || !command.request_id) {
        error = command.detail || error;
        return;
      }
      const url = "/api/vehicle-mileages?request_id=" + encodeURIComponent(command.request_id);
      while (!controller.signal.aborted) {
        await new Promise(resolve => window.setTimeout(resolve, 1500));
        const poll = await fetch(url, options);
        const data = await poll.json();
        if (poll.ok && data.status === "pending") continue;
        if (!poll.ok || data.status !== "completed" || !/^\d+$/.test(data.mileage)) {
          error = data.detail || error;
          return;
        }
        results.set(button, {vehicle, mileage: data.mileage, time: data.completed_at.slice(11, 19)});
        onUpdate(data);
        error = "";
        return;
      }
    } catch (_) {
      // Never replace entered mileage or display a raw server/transport exception.
    } finally {
      window.clearTimeout(timeout);
      window.clearInterval(timer);
      dialog.close();
      dialog.remove();
      if (controller.signal.aborted) error = "等待已達 60 秒，尚未確認里程。可重新讀取或手動登打。";
      if (error) {
        results.set(button, {vehicle, error});
        feedback.classList.add("is-error");
        feedback.textContent = error;
      }
    }
  }

  window.startVehicleMileageSync = function (onUpdate) {
    let pending = false;
    let reading = false;
    let generation = 0;
    document.addEventListener("click", async event => {
      const button = event.target.closest("[data-read-mileage]");
      if (!button || button.disabled || reading) return;
      const scope = button.closest(".vehicle-card") || button.form;
      const vehicle = scope.querySelector(`select[name="${button.dataset.readMileage}"]`)?.value;
      if (!vehicle) return;
      reading = true;
      generation += 1;
      try {
        await readMileage(button, vehicle, onUpdate);
      } finally {
        reading = false;
      }
    });
    async function refresh() {
      if (pending || reading || document.visibilityState === "hidden") return;
      const started = generation;
      pending = true;
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 5000);
      try {
        const response = await fetch("/api/vehicle-mileages", {cache: "no-store", signal: controller.signal});
        if (!response.ok) return;
        const data = await response.json();
        if (started !== generation || !data || !data.mileages || !data.times || !data.history) return;
        onUpdate(data);
      } catch (_) {
        // Keep the current reference while NAS is temporarily unavailable.
      } finally {
        window.clearTimeout(timeout);
        pending = false;
      }
    }
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    window.setInterval(refresh, 30000);
    refresh();
  };
}());
