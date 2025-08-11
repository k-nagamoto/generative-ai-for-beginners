(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  // Wizard navigation
  $$(".steps li").forEach(li => li.addEventListener("click", () => gotoStep(+li.dataset.step)));
  $$(".next").forEach(btn => btn.addEventListener("click", () => gotoStep(+btn.dataset.next)));
  $$(".prev").forEach(btn => btn.addEventListener("click", () => gotoStep(+btn.dataset.prev)));

  function gotoStep(n) {
    $$(".steps li").forEach(li => li.classList.toggle("active", +li.dataset.step === n));
    $$(".step-panel").forEach(p => p.classList.add("hidden"));
    $("#step" + n).classList.remove("hidden");
  }

  // CSV parsing (timestamp,generation_kWh) / (timestamp,demand_kWh)
  function parseCsv(text) {
    const lines = text.trim().split(/\r?\n/);
    const rows = [];
    for (let i = 1; i < lines.length; i++) {
      const [ts, val] = lines[i].split(/,\s*/);
      if (!ts) continue;
      rows.push({ t: ts, kwh: Number(val || 0) });
    }
    return rows;
  }

  // Dummy data generation
  function generateDummy(timescale, hours = 24) {
    const stepMin = timescale === '15min' ? 15 : timescale === '30min' ? 30 : 60;
    const n = Math.floor((hours * 60) / stepMin);
    const baseDate = new Date('2025-07-01T00:00:00+09:00');
    const gen = [], load = [];
    for (let i = 0; i < n; i++) {
      const ts = new Date(baseDate.getTime() + i * stepMin * 60000);
      const hour = ts.getHours() + ts.getMinutes() / 60;
      // simple bell curve PV between 6-18h
      const pv = Math.max(0, Math.sin(((hour - 6) / 12) * Math.PI)) * 1.2;
      // load with evening bump
      const ld = 0.8 + 0.6 * Math.sin(((hour - 19) / 12) * Math.PI) ** 2;
      gen.push({ t: ts.toISOString(), kwh: +pv.toFixed(3) });
      load.push({ t: ts.toISOString(), kwh: +ld.toFixed(3) });
    }
    return { gen, load };
  }

  // File inputs
  let generation = [];
  let demand = [];

  $("#genFile").addEventListener("change", async (e) => {
    const f = e.target.files[0]; if (!f) return;
    const text = await f.text();
    generation = parseCsv(text);
  });
  $("#loadFile").addEventListener("change", async (e) => {
    const f = e.target.files[0]; if (!f) return;
    const text = await f.text();
    demand = parseCsv(text);
  });
  $("#genDummy").addEventListener("click", () => {
    const { gen } = generateDummy($("#timescale").value);
    generation = gen;
    alert("発電ダミーデータを生成しました");
  });
  $("#loadDummy").addEventListener("click", () => {
    const { load } = generateDummy($("#timescale").value);
    demand = load;
    alert("需要ダミーデータを生成しました");
  });

  // Tariff bands UI
  const tariffsDiv = $("#tariffs");
  $("#addTariff").addEventListener("click", () => addTariffRow());
  function addTariffRow(from = "00:00", to = "06:00", price = 18) {
    const wrap = document.createElement("div");
    wrap.className = "row";
    wrap.innerHTML = `
      <label>from <input type="time" value="${from}" class="tar-from"/></label>
      <label>to <input type="time" value="${to}" class="tar-to"/></label>
      <label>円/kWh <input type="number" value="${price}" class="tar-price"/></label>
      <button type="button" class="del">削除</button>
    `;
    wrap.querySelector(".del").onclick = () => wrap.remove();
    tariffsDiv.appendChild(wrap);
  }
  addTariffRow("00:00", "08:00", 18);
  addTariffRow("08:00", "22:00", 26);
  addTariffRow("22:00", "24:00", 18);

  // Run simulation
  $("#run").addEventListener("click", async () => {
    if (!generation.length || !demand.length) {
      alert("発電/需要データを入力（またはダミー生成）してください");
      return;
    }
    const timescale = $("#timescale").value;
    const params = {
      transmission_factor: Number($("#transmission").value)/100,
      charge_eff: Number($("#chargeEff").value)/100,
      discharge_eff: Number($("#dischargeEff").value)/100,
      dod: Number($("#dod").value)/100,
      max_charge_kw: $("#maxCh").value ? Number($("#maxCh").value) : null,
      max_discharge_kw: $("#maxDis").value ? Number($("#maxDis").value) : null,
      tariff: $$(".tar-from").map((_,i) => ({
        from: $$(".tar-from")[i].value,
        to: $$(".tar-to")[i].value,
        yen_per_kwh: Number($$(".tar-price")[i].value)
      })),
      sell_allowed: $("#sellAllowed").checked,
      sell_price: Number($("#sellPrice").value),
      objective: $("#objective").value,
    };
    const co2 = $("#co2").value; if (co2) params.co2_factor_kg_per_kwh = Number(co2);

    const capacity_scan = {
      min: Number($("#capMin").value),
      max: Number($("#capMax").value),
      step: Number($("#capStep").value),
    };

    try {
      const res = await fetch('/api/simulate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ timescale, generation, demand, params, capacity_scan })
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Error');
      renderResults(data);
      gotoStep(3);
      $("#results").classList.remove("hidden");
      $$(".steps li").forEach(li => li.classList.remove("active"));
    } catch (e) {
      alert('エラー: ' + e.message);
    }
  });

  // Charts and KPIs
  let chart1, chart2; // capacity curves
  function renderResults(data) {
    $("#kpiCap").textContent = `${data.recommended_capacity_kwh.toLocaleString()} kWh`;
    $("#kpiSelf").textContent = `${pct(data.kpis_before.self_consumption_rate)} → ${pct(data.kpis_after.self_consumption_rate)}`;
    $("#kpiUtil").textContent = `${pct(data.kpis_before.utilization_rate)} → ${pct(data.kpis_after.utilization_rate)}`;
    $("#kpiCost").textContent = `${yen(data.kpis_before.annual_cost_yen)} → ${yen(data.kpis_after.annual_cost_yen)}`;

    const cap = data.curves.capacity;
    const selfR = data.curves.self_consumption;
    const cost = data.curves.annual_cost;

    if (chart1) chart1.destroy();
    if (chart2) chart2.destroy();

    chart1 = new Chart($("#chart1"), {
      type: 'line',
      data: { labels: cap, datasets: [{ label: '自家消費率', data: selfR, borderColor: '#22c55e' }] },
      options: { scales: { x: { title: { display: true, text: '容量 (kWh)'}}, y:{ ticks:{ callback:v=>pct(v)}}}}
    });

    chart2 = new Chart($("#chart2"), {
      type: 'line',
      data: { labels: cap, datasets: [{ label: '年間コスト(円)', data: cost, borderColor: '#60a5fa' }] },
      options: { scales: { x: { title: { display: true, text: '容量 (kWh)'}}, y:{ ticks:{ callback:v=>yen(v)}}}}
    });

    $("#exportJson").onclick = () => download('result.json', JSON.stringify(data, null, 2));
  }

  const pct = v => (v*100).toFixed(1) + '%';
  const yen = v => Math.round(v).toLocaleString() + ' 円';
  function download(filename, text) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
    a.download = filename; a.click();
  }
})();