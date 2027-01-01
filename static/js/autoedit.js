/* AI Super Generator App — Video Generator: ตัดต่อด้วย AI (ขอแผน → แก้แผน → สั่งตัดต่อ → ประวัติแผน) */
(function () {
  if (!window.VG || VG.page !== "project") return;
  const dataEl = document.getElementById("vpAutoedit");
  const card = document.getElementById("aeCard");
  if (!dataEl || !card) return;
  const AE = JSON.parse(dataEl.textContent);
  const $ = (s, r = document) => r.querySelector(s);
  const clipIds = AE.clips.map((c) => c.scene_id);
  let sourceId = null; // แผนในประวัติที่กำลังแก้อยู่ (ส่งไปเป็น plan_id)
  let busy = false;

  // ---------- helpers ----------
  function toast(msg, kind = "success") {
    let box = document.getElementById("toasts");
    if (!box) {
      box = document.createElement("div");
      box.id = "toasts";
      box.className = "toasts";
      document.body.appendChild(box);
    }
    const t = document.createElement("div");
    t.className = `toast toast-${kind}`;
    t.textContent = msg;
    box.appendChild(t);
    setTimeout(() => t.classList.add("hide"), 3500);
    setTimeout(() => t.remove(), 4200);
  }
  async function post(url, data) {
    try {
      const r = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": VG.csrf },
        body: JSON.stringify(data || {}),
        credentials: "same-origin",
      });
      const d = await r.json().catch(() => ({}));
      return { status: r.status, ...d, ok: r.ok && d.ok !== false };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  }
  function el(tag, attrs = {}, children = []) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "text") n.textContent = v;
      else if (k === "class") n.className = v;
      else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children) n.append(c);
    return n;
  }
  const num = (v, d = 0) => {
    const f = parseFloat(v);
    return Number.isFinite(f) ? f : d;
  };
  const fmt = (v) => String(Math.round(num(v) * 100) / 100);
  const exact = (v) => String(Math.round(num(v) * 1000) / 1000); // ละเอียดเท่าเซิร์ฟเวอร์ เปิดแผนแล้วส่งกลับต้องได้ค่าเดิม
  // ---------- กล่องแจ้งปัญหา ----------
  // ปัญหาหนึ่งข้อจากเซิร์ฟเวอร์ (editplan._issue): {part, index, field, title, problem, fix}
  function issueList(items, fixLabel, onJump) {
    return el(
      "ol",
      { class: "ae-issue-list" },
      items.map((p) => {
        const body = el("div", { class: "ae-issue-body" }, [
          el("b", { text: p.title }),
          el("p", { text: p.problem }),
          el("p", { class: "ae-issue-fix" }, [el("span", { text: fixLabel }), p.fix]),
        ]);
        const li = el("li", {}, [body]);
        if (onJump && issueTarget(p)) {
          const go = el("button", { type: "button", class: "btn btn-ghost sm", text: "ไปที่จุดนี้", "aria-label": "ไปที่ " + p.title });
          go.addEventListener("click", () => onJump(p));
          li.append(go);
        }
        return li;
      }),
    );
  }
  function issueHead(icon, title, hint) {
    return el("div", { class: "ae-issues-head" }, [
      el("span", { class: "ae-issues-icon", "aria-hidden": "true", text: icon }),
      el("div", {}, [el("b", { text: title }), ...(hint ? [el("p", { text: hint })] : [])]),
    ]);
  }
  // ปัญหาตอนขอแผนจาก AI (ยังไม่มีแถวให้แก้)
  function showError(msg, problems) {
    const box = $("#aeError");
    box.textContent = "";
    box.hidden = !msg;
    if (!msg) return;
    box.append(issueHead("!", msg));
    if (problems && problems.length) box.append(issueList(problems.slice(0, 12), "วิธีแก้"));
    box.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  // ปัญหาของแผนในตัวแก้แผน: กล่องเหนือปุ่มสั่งตัดต่อ + ไฮไลต์แถวที่มีปัญหา
  const issueBox = $("#aeIssues");
  const SETTINGS = { "subtitles.font_size": "#aeFont", "sfx.volume": "#aeSfxVol", "music.volume": "#aeVol", "music.fade": "#aeFadeIn" };
  let sentRows = {}; // แถวในหน้าตามลำดับที่ส่งไปล่าสุด (ไม่นับแถวที่ยังไม่มีข้อความ)
  function issueTarget(p) {
    if (p.index === null || p.index === undefined) return $(SETTINGS[`${p.part}.${p.field}`] || "#aeNoTarget");
    const row = (sentRows[p.part] || [])[p.index];
    return row && row.isConnected ? row : null;
  }
  function jumpTo(p) {
    const target = issueTarget(p);
    if (!target) return;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    const input = target.matches("input") ? target : $(`[data-f=${p.field || "start"}]`, target);
    if (input) input.focus({ preventScroll: true });
  }
  function clearIssues() {
    issueBox.hidden = true;
    issueBox.textContent = "";
    issueBox.className = "ae-issues";
    document.querySelectorAll("#aeEditor .ae-bad, #aeEditor .ae-adjust").forEach((n) => n.classList.remove("ae-bad", "ae-adjust"));
    document.querySelectorAll("#aeEditor .ae-row-note").forEach((n) => n.remove());
  }
  function markRows(items, cls) {
    items.forEach((p) => {
      const target = issueTarget(p);
      if (!target) return;
      target.classList.add(cls);
      if (target.classList.contains("ae-row")) target.append(el("p", { class: "ae-row-note", text: p.problem }));
    });
  }
  // r = คำตอบของเซิร์ฟเวอร์; reveal = ผู้ใช้เพิ่งกดปุ่ม ต้องเลื่อนให้เห็น (ระหว่างพิมพ์ไม่เลื่อนจอ)
  function showIssues(r, reveal) {
    const had = !issueBox.hidden && !issueBox.classList.contains("ok");
    const wasOk = !issueBox.hidden && issueBox.classList.contains("ok");
    clearIssues();
    const problems = r.problems || [],
      changes = r.changes || [];
    if (problems.length) {
      issueBox.classList.add("bad");
      issueBox.append(
        issueHead("!", problems.some((p) => p.part) ? `ต้องแก้ ${problems.length} จุดก่อนสั่งตัดต่อ` : "ทำรายการไม่สำเร็จ", problems.some(issueTarget) ? "แก้แล้วระบบจะตรวจให้ใหม่เอง" : ""),
        issueList(problems, "วิธีแก้", jumpTo),
      );
      markRows(problems, "ae-bad");
    } else if (changes.length) {
      issueBox.classList.add("adjust");
      const view = el("button", { type: "button", class: "btn btn-ghost sm", text: "ปรับให้ดูก่อน" });
      const go = el("button", { type: "button", class: "btn btn-primary sm", text: "ปรับแล้วตัดต่อเลย" });
      view.addEventListener("click", () => {
        if (busy) return;
        fillEditor(r.plan);
        toast("ปรับแผนแล้ว ตรวจดูแล้วกดสั่งตัดต่อได้เลย");
      });
      go.addEventListener("click", () => apply(true));
      issueBox.append(
        issueHead("✦", `มี ${changes.length} จุดไม่พอดีกับวิดีโอที่ตัดใหม่ ระบบปรับให้ได้`, "แก้เองก็ได้ ระบบจะตรวจให้ใหม่เอง"),
        issueList(changes, "ระบบจะ", jumpTo),
        el("div", { class: "ae-issues-actions" }, [view, go]),
      );
      markRows(changes, "ae-adjust");
    } else if (had || wasOk) {
      issueBox.classList.add("ok");
      issueBox.append(issueHead("✓", "แก้ครบแล้ว แผนพร้อมตัดต่อ"));
    } else return;
    issueBox.hidden = false;
    if (reveal) issueBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
  // คำตอบที่ไม่มีรายการปัญหา (เซิร์ฟเวอร์ล่ม เน็ตหลุด ไม่มีสิทธิ์) ก็ต้องบอกว่าเกิดอะไรและทำอะไรต่อ
  function asProblems(r, fallback) {
    if (r.problems && r.problems.length) return r;
    const offline = !r.status;
    return {
      problems: [
        {
          title: offline ? "เชื่อมต่อเซิร์ฟเวอร์ไม่ได้" : fallback,
          problem: offline ? "คำสั่งยังไม่ถึงระบบ แผนที่แก้ยังอยู่ในหน้านี้" : r.error || `เซิร์ฟเวอร์ตอบกลับผิดปกติ (รหัส ${r.status})`,
          fix: offline ? "ตรวจว่าเซิร์ฟเวอร์ทำงานอยู่และอินเทอร์เน็ตใช้ได้ แล้วกดอีกครั้ง" : "ลองกดอีกครั้ง ถ้ายังไม่ได้ให้แจ้งผู้ดูแลพร้อมข้อความนี้",
        },
      ],
    };
  }
  // ตรวจแผนเองหลังหยุดแก้สักครู่ เพื่อให้เห็นปัญหาก่อนกดสั่งตัดต่อ
  let checkTimer = null,
    checkSeq = 0;
  function stopCheck() {
    clearTimeout(checkTimer);
    checkSeq++;
  }
  function queueCheck() {
    stopCheck();
    if (!AE.allowed || VG.active) return;
    checkTimer = setTimeout(async () => {
      if (busy || $("#aeEditor").hidden) return;
      const seq = ++checkSeq;
      const r = await post(VG.editPlanApplyUrl, { plan: collect(), plan_id: sourceId, check: true });
      if (seq === checkSeq && !busy && (r.ok || r.problems)) showIssues(r, false);
    }, 700);
  }

  // ---------- ตัวแก้แผน ----------
  const segBox = $("#aeSegments"),
    subBox = $("#aeSubs"),
    textBox = $("#aeTexts"),
    sfxBox = $("#aeSfx");

  function clipSelect(value) {
    const s = el("select", { class: "input sm", "data-f": "clip", "aria-label": "คลิป" });
    AE.clips.forEach((c, i) => {
      const o = el("option", { value: i, text: `${c.label} (${fmt(c.duration)}s)` });
      if (i === value) o.selected = true;
      s.append(o);
    });
    return s;
  }
  function transSelect(value) {
    const s = el("select", { class: "input sm", "data-f": "ttype", "aria-label": "ทรานซิชัน" });
    AE.transitions.forEach((t) => {
      const o = el("option", { value: t, text: t === "cut" ? "cut (ตัดตรง)" : t });
      if (t === value) o.selected = true;
      s.append(o);
    });
    return s;
  }
  function numInput(field, value, label, attrs = {}) {
    return el("input", {
      class: "input sm ae-num",
      type: "number",
      step: "0.1",
      min: "0",
      "data-f": field,
      value: exact(value),
      "aria-label": label,
      title: label,
      ...attrs,
    });
  }
  function rowButtons(withMove) {
    const box = el("span", { class: "ae-row-btns" });
    if (withMove) {
      box.append(el("button", { type: "button", class: "icon-btn sm", "data-act": "up", title: "เลื่อนขึ้น", text: "↑" }));
      box.append(el("button", { type: "button", class: "icon-btn sm", "data-act": "down", title: "เลื่อนลง", text: "↓" }));
    }
    box.append(el("button", { type: "button", class: "icon-btn sm danger", "data-act": "del", title: "ลบ", text: "✕" }));
    return box;
  }
  function segRow(seg) {
    const t = seg.transition || { type: "cut", duration: 0 };
    const clip = Number.isInteger(seg.clip) ? seg.clip : 0;
    return el("div", { class: "ae-row ae-seg" }, [
      el("b", { class: "ae-idx" }),
      clipSelect(clip),
      el("label", { class: "small" }, ["ตั้งแต่ ", numInput("start", seg.start ?? 0, "เริ่ม (วินาที)")]),
      el("label", { class: "small" }, ["ถึง ", numInput("end", seg.end ?? AE.clips[clip]?.duration ?? 1, "จบ (วินาที)")]),
      el("label", { class: "small ae-trans" }, ["เข้าด้วย ", transSelect(t.type), numInput("tdur", t.duration || 0, "ความยาวทรานซิชัน (วินาที)", { max: "3" })]),
      rowButtons(true),
    ]);
  }
  function subRow(it) {
    return el("div", { class: "ae-row ae-sub" }, [
      el("label", { class: "small" }, ["ตั้งแต่ ", numInput("start", it.start ?? 0, "เริ่ม (วินาที)")]),
      el("label", { class: "small" }, ["ถึง ", numInput("end", it.end ?? 2, "จบ (วินาที)")]),
      el("input", { class: "input sm ae-text", "data-f": "text", value: it.text || "", maxlength: "200", placeholder: "ข้อความซับ", "aria-label": "ข้อความซับ" }),
      rowButtons(false),
    ]);
  }
  function optSelect(field, options, value, label) {
    const s = el("select", { class: "input sm", "data-f": field, "aria-label": label, title: label });
    for (const [v, text] of Object.entries(options)) {
      const o = el("option", { value: v, text });
      if (v === value) o.selected = true;
      s.append(o);
    }
    return s;
  }
  // เลือกเสียง + ปุ่มฟังตัวอย่าง (allowNone = ข้อความที่ไม่ต้องมีเสียง)
  let player = null;
  function fillSounds(s, value, allowNone) {
    s.textContent = "";
    if (allowNone) s.append(el("option", { value: "", text: "ไม่มีเสียง" }));
    AE.sounds.forEach((x) => s.append(el("option", { value: x.ref, text: x.label })));
    if (value && !AE.sounds.some((x) => x.ref === value)) s.append(el("option", { value, text: "(เสียงถูกลบแล้ว)" }));
    s.value = value || (allowNone ? "" : AE.sounds[0].ref);
  }
  function soundPicker(value, allowNone) {
    const s = el("select", { class: "input sm", "data-f": "sound", "aria-label": "เสียงเอฟเฟกต์", title: "เสียงเอฟเฟกต์" });
    if (allowNone) s.dataset.none = "1";
    fillSounds(s, value, allowNone);
    const play = el("button", { type: "button", class: "icon-btn sm", title: "ฟังตัวอย่าง", "aria-label": "ฟังตัวอย่างเสียง", text: "▶" });
    play.addEventListener("click", () => {
      const x = AE.sounds.find((y) => y.ref === s.value);
      if (!x) return;
      if (player) player.pause();
      player = new Audio(x.url);
      player.volume = Math.min(1, Math.max(0, num($("#aeSfxVol").value, 0.6)));
      player.play().catch(() => toast("เล่นเสียงไม่ได้", "error"));
    });
    return el("span", { class: "ae-inline" }, [s, play]);
  }
  function sfxRow(it) {
    return el("div", { class: "ae-row" }, [
      el("label", { class: "small" }, ["ที่วินาที ", numInput("time", it.time ?? 0, "เวลา (วินาที)")]),
      soundPicker(it.sound, false),
      rowButtons(false),
    ]);
  }
  function textRow(it) {
    const input = el("textarea", { class: "input sm ae-text", "data-f": "text", rows: "2", maxlength: "120", placeholder: "ข้อความบนจอ (ขึ้นบรรทัดใหม่ได้ ไม่เกิน 3 บรรทัด)", "aria-label": "ข้อความบนจอ" });
    input.value = it.text || "";
    const row = el("div", { class: "ae-row ae-textfx" }, [
      el("label", { class: "small" }, ["ตั้งแต่ ", numInput("start", it.start ?? 0, "เริ่ม (วินาที)")]),
      el("label", { class: "small" }, ["ถึง ", numInput("end", it.end ?? 3, "จบ (วินาที)")]),
      optSelect("style", AE.text_styles, it.style || "point", "รูปแบบ"),
      optSelect("position", AE.text_positions, it.position || "bottom-left", "ตำแหน่ง"),
      optSelect("animation", AE.text_animations, it.animation || "slide-left", "แอนิเมชัน"),
      soundPicker(it.sfx, true),
      input,
      rowButtons(false),
    ]);
    if (it.point) {
      row.dataset.point = it.point; // ข้อความนี้ย่อมาจากจุดขายข้อไหน
      row.insertBefore(el("span", { class: "muted small", text: `จากจุดขายข้อ ${it.point}` }), row.lastElementChild);
    }
    return row;
  }
  function refresh() {
    [...segBox.children].forEach((r, i) => {
      $(".ae-idx", r).textContent = i + 1;
      $(".ae-trans", r).hidden = i === 0; // ช่วงแรกเป็น cut เสมอ
    });
    const p = collect();
    const total =
      p.segments.reduce((a, s) => a + Math.max(0, s.end - s.start), 0) -
      p.segments.slice(1).reduce((a, s) => a + (s.transition.type === "cut" ? 0 : s.transition.duration), 0);
    $("#aeTotal").textContent = `${p.segments.length} ช่วง · ยาวประมาณ ${fmt(total)} วินาที`;
  }
  function collect() {
    const segments = [...segBox.children].map((r, i) => {
      const type = i === 0 ? "cut" : $("[data-f=ttype]", r).value;
      return {
        clip: parseInt($("[data-f=clip]", r).value, 10),
        start: num($("[data-f=start]", r).value),
        end: num($("[data-f=end]", r).value),
        transition: { type, duration: type === "cut" ? 0 : num($("[data-f=tdur]", r).value) },
      };
    });
    const filled = (box) => [...box.children].filter((r) => $("[data-f=text]", r).value.trim());
    sentRows = { segments: [...segBox.children], subtitles: filled(subBox), texts: filled(textBox), sfx: [...sfxBox.children] };
    const items = sentRows.subtitles.map((r) => ({
      start: num($("[data-f=start]", r).value),
      end: num($("[data-f=end]", r).value),
      text: $("[data-f=text]", r).value.trim(),
    }));
    const texts = sentRows.texts.map((r) => ({
      start: num($("[data-f=start]", r).value),
      end: num($("[data-f=end]", r).value),
      text: $("[data-f=text]", r).value.trim(),
      style: $("[data-f=style]", r).value,
      position: $("[data-f=position]", r).value,
      animation: $("[data-f=animation]", r).value,
      sfx: $("[data-f=sound]", r).value || null,
      point: r.dataset.point ? parseInt(r.dataset.point, 10) : null,
    }));
    return {
      version: 1,
      segments,
      subtitles: { burn: $("#aeBurn").checked, position: $("#aeSubPos").value, font_size: Math.round(num($("#aeFont").value, 28)), items },
      texts: { accent: $("#aeAccent").value, items: texts },
      sfx: {
        volume: num($("#aeSfxVol").value, 0.6),
        items: [...sfxBox.children].map((r) => ({ time: num($("[data-f=time]", r).value), sound: $("[data-f=sound]", r).value })),
      },
      music: { enabled: $("#aeMusic").checked, volume: num($("#aeVol").value, 0.25), fade_in: num($("#aeFadeIn").value, 1), fade_out: num($("#aeFadeOut").value, 2) },
      notes: $("#aeNotes").dataset.notes || "",
    };
  }
  function fillEditor(plan) {
    stopCheck();
    clearIssues();
    segBox.textContent = "";
    subBox.textContent = "";
    textBox.textContent = "";
    sfxBox.textContent = "";
    (plan.segments || []).forEach((s) => segBox.append(segRow(s)));
    const subs = plan.subtitles || {};
    (subs.items || []).forEach((it) => subBox.append(subRow(it)));
    $("#aeBurn").checked = subs.burn !== false;
    $("#aeSubPos").value = subs.position === "top" ? "top" : "bottom";
    $("#aeFont").value = subs.font_size || 28;
    const texts = plan.texts || {}; // แผนเก่าก่อนมีข้อความบนจอไม่มีส่วนนี้
    (texts.items || []).forEach((it) => textBox.append(textRow(it)));
    $("#aeAccent").value = texts.accent || AE.text_accent;
    const sfx = plan.sfx || {};
    $("#aeSfxVol").value = sfx.volume ?? 0.6;
    (sfx.items || []).forEach((it) => sfxBox.append(sfxRow(it)));
    const music = plan.music || {};
    $("#aeMusic").checked = music.enabled !== false;
    $("#aeVol").value = music.volume ?? 0.25;
    $("#aeFadeIn").value = music.fade_in ?? 1;
    $("#aeFadeOut").value = music.fade_out ?? 2;
    const notes = $("#aeNotes");
    notes.dataset.notes = plan.notes || "";
    notes.textContent = plan.notes ? "💡 " + plan.notes : "";
    notes.hidden = !plan.notes;
    refresh();
  }
  function openEditor(plan, id, title) {
    sourceId = id;
    showError("");
    fillEditor(plan);
    $("#aeEditorTitle").textContent = title;
    $("#aeEditor").hidden = false;
    $("#aeEditor").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  segBox.addEventListener("input", refresh);
  segBox.addEventListener("change", (e) => {
    if (e.target.dataset.f === "clip") {
      // เปลี่ยนเป็นคลิปที่สั้นกว่า → ช่วงเดิมอาจเลยท้ายคลิปใหม่
      const row = e.target.closest(".ae-row"),
        start = $("[data-f=start]", row),
        end = $("[data-f=end]", row),
        max = AE.clips[+e.target.value].duration;
      if (num(end.value) > max) end.value = exact(max);
      if (num(start.value) >= num(end.value)) start.value = "0";
    }
    refresh();
  });
  for (const box of [segBox, subBox, textBox, sfxBox]) {
    box.addEventListener("click", (e) => {
      const b = e.target.closest("[data-act]");
      if (!b) return;
      const row = b.closest(".ae-row");
      if (b.dataset.act === "del") {
        if (box === segBox && segBox.children.length === 1) return toast("แผนต้องมีอย่างน้อย 1 ช่วง", "error");
        row.remove();
      } else if (b.dataset.act === "up" && row.previousElementSibling) row.parentNode.insertBefore(row, row.previousElementSibling);
      else if (b.dataset.act === "down" && row.nextElementSibling) row.parentNode.insertBefore(row.nextElementSibling, row);
      refresh();
    });
  }
  $("#aeEditor").addEventListener("input", queueCheck);
  $("#aeEditor").addEventListener("click", (e) => {
    if (e.target.closest("[data-act], #aeAddSeg, #aeAddSfx")) queueCheck();
  });
  const addSeg = $("#aeAddSeg");
  if (addSeg)
    addSeg.addEventListener("click", () => {
      segBox.append(segRow({ clip: 0, start: 0, end: AE.clips[0]?.duration || 1, transition: { type: "cut", duration: 0 } }));
      refresh();
    });
  const addSub = $("#aeAddSub");
  if (addSub)
    addSub.addEventListener("click", () => {
      const last = [...subBox.children].pop();
      const st = last ? num($("[data-f=end]", last).value) : 0;
      subBox.append(subRow({ start: st, end: st + 2, text: "" }));
      $("[data-f=text]", subBox.lastElementChild).focus();
    });
  const addText = $("#aeAddText");
  if (addText)
    addText.addEventListener("click", () => {
      const last = [...textBox.children].pop();
      const st = last ? num($("[data-f=start]", last).value) + 0.8 : 0;
      const en = last ? Math.max(num($("[data-f=end]", last).value), st + 1.5) : 3;
      textBox.append(textRow({ start: st, end: en }));
      $("[data-f=text]", textBox.lastElementChild).focus();
    });
  $("#aeAddSfx").addEventListener("click", () => {
    const last = [...sfxBox.children].pop();
    sfxBox.append(sfxRow({ time: last ? num($("[data-f=time]", last).value) + 1 : 0 }));
    refresh();
  });

  // ---------- เสียงของฉัน (ใช้ได้ทุกงาน) ----------
  const mySounds = $("#aeMySounds");
  function renderMySounds() {
    if (!mySounds) return;
    mySounds.textContent = "";
    const mine = AE.sounds.filter((x) => x.delete_url);
    if (!mine.length) mySounds.append(el("span", { class: "muted small", text: "ยังไม่มี" }));
    mine.forEach((x) => {
      const del = el("button", { type: "button", class: "icon-btn sm danger", title: "ลบเสียงนี้", "aria-label": "ลบเสียง " + x.label, text: "✕" });
      del.addEventListener("click", async () => {
        if (!confirm(`ลบเสียง "${x.label}"? แผนตัดต่อที่ใช้เสียงนี้จะไม่มีเสียงนี้เมื่อรวมวิดีโอใหม่`)) return;
        const r = await post(x.delete_url, {});
        if (!r.ok) return toast(r.error || "ลบเสียงไม่สำเร็จ", "error");
        AE.sounds = AE.sounds.filter((y) => y !== x);
        soundsChanged();
      });
      mySounds.append(el("span", { class: "pill sm" }, [x.label, del]));
    });
  }
  function soundsChanged() {
    document.querySelectorAll("#aeEditor select[data-f=sound]").forEach((s) => fillSounds(s, s.value, !!s.dataset.none));
    renderMySounds();
  }
  renderMySounds();
  const upBtn = $("#aeSfxUpload"),
    upFile = $("#aeSfxFile");
  if (upBtn) {
    upBtn.addEventListener("click", () => upFile.click());
    upFile.addEventListener("change", async () => {
      if (!upFile.files.length) return;
      const fd = new FormData();
      fd.append("file", upFile.files[0]);
      upFile.value = "";
      upBtn.disabled = true;
      try {
        const res = await fetch(VG.sfxUploadUrl, { method: "POST", headers: { "X-CSRFToken": VG.csrf }, body: fd, credentials: "same-origin" });
        const d = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(d.error || "อัปโหลดเสียงไม่สำเร็จ");
        AE.sounds.push(d.sound);
        soundsChanged();
        toast("เพิ่มเสียงแล้ว");
      } catch (e) {
        toast(e.message, "error");
      }
      upBtn.disabled = false;
    });
  }
  $("#aeClose").addEventListener("click", () => {
    $("#aeEditor").hidden = true;
    stopCheck();
    clearIssues();
  });

  // ---------- ถอดเสียงพูด ----------
  const sttMethod = $("#aeSttMethod"),
    sttLang = $("#aeSttLang");
  const usd = (v) => "$" + (v < 0.01 ? v.toFixed(4) : v.toFixed(2));
  if (sttMethod) {
    const secs = AE.clips.reduce((a, c) => a + c.duration, 0);
    for (const [k, m] of Object.entries(AE.stt_methods)) sttMethod.append(el("option", { value: k, text: `${m.label} · ${m.hint} (ประมาณ ${usd(secs * m.usd_per_second)})` }));
    sttMethod.value = AE.stt_method;
    for (const [k, label] of Object.entries(AE.stt_languages)) sttLang.append(el("option", { value: k, text: label }));
  }
  const loading = (text) => {
    $("#aeLoadingText").textContent = text || "";
    $("#aeLoading").hidden = !text;
  };
  const speechOptions = () => ({ method: sttMethod.value, language: sttLang.value });
  // ถอดทีละคลิป (คลิปที่เคยถอดแล้วเซิร์ฟเวอร์คืนผลเดิมทันที) — คืนข้อความผิดพลาด หรือ "" เมื่อครบ
  async function transcribeAll() {
    const opt = speechOptions();
    let cost = 0;
    for (const [i, c] of AE.clips.entries()) {
      loading(`กำลังถอดเสียงพูด คลิป ${i + 1}/${AE.clips.length}…`);
      const r = await post(c.transcribe_url, opt);
      if (!r.ok) return `${c.label}: ${r.error || "ถอดเสียงไม่สำเร็จ"}`;
      cost += r.cost || 0;
    }
    if (cost) toast(`ถอดเสียงเสร็จ ค่าใช้จ่าย ${usd(cost)}`);
    return "";
  }
  const speechBtn = $("#aeSpeechSubs");
  if (speechBtn)
    speechBtn.addEventListener("click", async () => {
      if (busy) return;
      if (subBox.children.length && !confirm("แทนที่ซับทั้งหมดในแผนนี้ด้วยซับจากเสียงพูด?")) return;
      busy = true;
      stopCheck();
      speechBtn.disabled = true;
      let error = await transcribeAll(),
        r = {};
      if (!error) {
        r = await post(VG.speechSubsUrl, { plan: collect(), ...speechOptions() });
        if (!r.ok) error = r.error || "สร้างซับไม่สำเร็จ";
      }
      loading("");
      busy = false;
      speechBtn.disabled = false;
      if (error) return showIssues(asProblems({ status: 400, ...r, error }, "สร้างซับจากเสียงพูดไม่สำเร็จ"), true);
      if (!r.items.length) return toast("ไม่พบเสียงพูดในช่วงที่ตัดไว้ ซับเดิมยังอยู่", "error");
      subBox.textContent = "";
      r.items.forEach((it) => subBox.append(subRow(it)));
      refresh();
      queueCheck();
    });

  // ---------- ขอแผนจาก AI ----------
  const planBtn = $("#aePlanBtn");
  if (planBtn)
    planBtn.addEventListener("click", async () => {
      if (busy) return;
      busy = true;
      planBtn.disabled = true;
      showError("");
      const target = $("#aeTarget").value.trim();
      const speech = $("#aeSpeech").checked ? speechOptions() : null;
      const sttError = speech ? await transcribeAll() : "";
      if (!sttError) loading("AI กำลังวางแผนตัดต่อ… (อาจใช้เวลาสักครู่)");
      const r = sttError ? { ok: false, error: sttError } : await post(VG.editPlanUrl, { brief: $("#aeBrief").value.trim(), selling_points: $("#aePoints").value.trim(), speech, target_duration: target || null });
      loading("");
      busy = false;
      planBtn.disabled = false;
      if (!r.ok) return showError(r.error || "AI วางแผนไม่สำเร็จ", r.problems);
      (r.clips || []).forEach((c, i) => {
        // ความยาวจริงจาก ffmpeg (ละเอียดกว่าค่าที่ปัดไว้ในหน้า)
        if (AE.clips[i] && AE.clips[i].scene_id === c.scene_id) AE.clips[i].duration = c.duration;
      });
      openEditor(r.plan, r.plan_id, "แผนจาก AI (ยังไม่ได้ใช้)");
      addHistory({ id: r.plan_id, status: "draft", status_label: "ร่างจาก AI", brief: $("#aeBrief").value.trim(), selling_points: $("#aePoints").value.trim(), created_at: "เมื่อสักครู่", scene_ids: clipIds, plan: r.plan, edited: false });
    });

  // ---------- สั่งใช้ / ยกเลิกแผน ----------
  async function apply(fit) {
    if (busy) return;
    if (!confirm("สั่งตัดต่อวิดีโอรวมใหม่ตามแผนนี้? วิดีโอรวมเดิมจะถูกแทนที่")) return;
    busy = true;
    stopCheck();
    const btn = $("#aeApply");
    btn.disabled = true;
    const r = await post(VG.editPlanApplyUrl, { plan: collect(), plan_id: sourceId, fit });
    if (!r.ok) {
      busy = false;
      btn.disabled = false;
      return showIssues(r.needs_confirm ? r : asProblems(r, "สั่งตัดต่อไม่สำเร็จ"), true);
    }
    if (window.__vgCheckBadge) window.__vgCheckBadge();
    location.reload();
  }
  $("#aeApply").addEventListener("click", () => apply(false));
  const clearBtn = $("#aeClear");
  if (clearBtn)
    clearBtn.addEventListener("click", async () => {
      if (busy || !confirm("เลิกใช้แผนตัดต่อ AI แล้วรวมคลิปแบบต่อกันตามลำดับ?")) return;
      busy = true;
      clearBtn.disabled = true;
      const r = await post(VG.editPlanApplyUrl, { clear: true });
      if (!r.ok) {
        busy = false;
        clearBtn.disabled = false;
        return toast(r.error || "ยกเลิกแผนไม่สำเร็จ", "error");
      }
      location.reload();
    });

  // ---------- ประวัติแผน ----------
  const histList = $("#aeHistList");
  const sameClips = (ids) => ids.length === clipIds.length && ids.every((v, i) => v === clipIds[i]);
  function historyItem(p) {
    const usable = AE.allowed && !VG.active && p.plan && sameClips(p.scene_ids || []);
    const btn = el("button", {
      type: "button",
      class: "btn btn-ghost sm",
      text: "เปิดแผนนี้",
      disabled: !usable,
      title: usable ? "เปิดในตัวแก้แผนเพื่อดู แก้ หรือใช้ซ้ำ" : !AE.allowed ? "เฉพาะบัญชี Pro / Admin" : "คลิปเปลี่ยนไปหลังจากวางแผนนี้",
    });
    btn.addEventListener("click", () => openEditor(p.plan, p.id, `แผน #${p.id} · ${p.status_label}`));
    const tags = [el("span", { class: `status-pill sm ae-st-${p.status}`, text: p.status_label })];
    if (p.edited && p.status !== "draft") tags.push(el("span", { class: "pill sm", text: p.by_ai === false ? "เขียนเอง" : "แก้จากร่าง AI" }));
    return el("div", { class: "ae-hist-item" }, [
      el("div", { class: "ae-hist-top" }, [el("b", { text: `#${p.id}` }), ...tags, el("span", { class: "muted small", text: p.created_at })]),
      el("p", { class: "small" + (p.brief ? "" : " muted"), text: p.brief || "(ไม่ได้ระบุโจทย์)" }),
      ...(p.selling_points ? [el("p", { class: "small", text: "จุดขาย:\n" + p.selling_points })] : []),
      btn,
    ]);
  }
  function addHistory(p) {
    AE.plans.unshift(p);
    histList.prepend(historyItem(p));
    $("#aeHistCount").textContent = AE.plans.length;
    $("#aeHistory").hidden = false;
  }
  AE.plans.forEach((p) => histList.append(historyItem(p)));

  // เปิดแผนที่ใช้อยู่ให้แก้ต่อได้ทันที (ถ้าคลิปยังตรงกับแผน)
  const current = AE.plans.find((p) => p.id === AE.applied_id);
  if (current && AE.allowed && !VG.active && sameClips(current.scene_ids || [])) {
    const open = el("button", { type: "button", class: "btn btn-ghost sm", text: "แก้แผนนี้" });
    open.addEventListener("click", () => openEditor(current.plan, current.id, `แผน #${current.id} · ใช้อยู่`));
    $("#aeCurrent").insertBefore(open, $("#aeClear"));
  }
})();
