(function () {
  "use strict";
  // The API returns newest first. Use only records before this case, including on backfills.
  window.showMileageHistoryWarning = function (hint, history, caseStamp) {
    const cutoff = /^\d{12}$/.test(caseStamp) ? caseStamp : "";
    const readings = Array.isArray(history) ? history.filter(row => row && (!cutoff || row.time < cutoff)) : [];
    const [latest, previous, older] = readings;
    const valid = row => row && /^\d{12}$/.test(row.time) && /^\d{1,12}$/.test(row.mileage);
    const reversed = Boolean(valid(latest) && valid(previous) && latest.time > previous.time &&
      previous.time !== older?.time && Number(latest.mileage) < Number(previous.mileage));
    hint.classList.toggle("is-mileage-warning", reversed);
    const panel = hint.closest(".mileage-hint-panel");
    if (panel) panel.hidden = !reversed;
    if (!reversed) return false;
    const format = ({time, mileage}) =>
      `${time.slice(4, 6)}/${time.slice(6, 8)} ${time.slice(8, 10)}:${time.slice(10)} · ${mileage} 公里`;
    const drop = Number(previous.mileage) - Number(latest.mileage);
    hint.textContent = `同步紀錄顯示里程倒退 ${drop} 公里。\n前筆　${format(previous)}\n後筆　${format(latest)}\n請核對 PPE 車號、時間和儀表里程。`;
    return true;
  };

  window.startVehicleMileageSync = function (onUpdate) {
    let pending = false;
    async function refresh() {
      if (pending || document.visibilityState === "hidden") return;
      pending = true;
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 5000);
      try {
        const response = await fetch("/api/vehicle-mileages", {cache: "no-store", signal: controller.signal});
        if (!response.ok) return;
        const data = await response.json();
        if (!data || !data.mileages || !data.times || !data.history) return;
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
