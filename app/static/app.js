// Small helpers for the pay-period form. The server re-checks everything.
(function () {
  const num = (s) => {
    s = (s || "").replace(/[$,\s]/g, "");
    if (!s) return 0;
    return s.split("+").reduce((t, p) => t + (parseFloat(p) || 0), 0);
  };

  // Paychecks: pay x (1 - retain%) = transferred
  document.querySelectorAll("tr.paycheck").forEach((row) => {
    const gross = row.querySelector(".gross");
    const pct = row.querySelector(".pct");
    const tr = row.querySelector(".transferred");
    const update = () => {
      if (!gross.value.trim()) { tr.value = ""; return; }
      const g = num(gross.value), p = parseFloat(pct.value || row.dataset.default) || 0;
      tr.value = (g - (g * p) / 100).toFixed(2);
    };
    gross.addEventListener("input", update);
    pct.addEventListener("input", update);
    tr.addEventListener("input", () => {
      const g = num(gross.value), t = num(tr.value);
      if (g) pct.value = (((g - t) / g) * 100).toFixed(2);
    });
  });

  // Running expenses total
  const total = document.getElementById("exp-total");
  const pays = document.querySelectorAll("input.payment");
  const sum = () => {
    let t = 0;
    pays.forEach((i) => (t += num(i.value)));
    if (total) total.textContent = "· $" + t.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };
  pays.forEach((i) => i.addEventListener("input", sum));
  sum();

  // Extra "other income" lines
  const add = document.getElementById("add-other");
  if (add) add.addEventListener("click", () => {
    const body = document.querySelector("#other-income tbody");
    const row = body.lastElementChild.cloneNode(true);
    row.querySelectorAll("input").forEach((i) => (i.value = ""));
    body.appendChild(row);
    row.querySelector("input").focus();
  });

  // Warn before leaving with unsaved changes
  const form = document.getElementById("period-form");
  if (form) {
    let dirty = false;
    form.addEventListener("input", () => (dirty = true));
    form.addEventListener("submit", () => (dirty = false));
    window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });
  }
})();
