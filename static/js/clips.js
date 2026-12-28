/* AI Super Generator App — Video Generator: คลิปจากภายนอก (อัปโหลด / จัดลำดับ / รวม) */
(function () {
  if (!window.VG || VG.page !== "project") return;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const list = $("#vpScenes"),
    drop = $("#clipDrop"),
    input = $("#clipFiles"),
    status = $("#clipStatus");
  const saveBtn = $("#clipSaveOrder"),
    mergeBtn = $("#clipMerge");
  if (!list || !drop) return;
  const EXTS = (input.accept || "")
    .split(",")
    .map((e) => e.trim().toLowerCase())
    .filter(Boolean);
  let busy = false,
    dirty = false;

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
      return { ok: r.ok && d.ok !== false, ...d };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  }
  const cards = () => $$(".vp-scene", list);
  const durOf = (card) => {
    const m = ($("[data-role=range]", card) || {}).textContent?.match(
      /(\d+)s\s*–\s*(\d+)s/,
    );
    return m ? Number(m[2]) - Number(m[1]) : 0;
  };

  // ---------- จัดลำดับ ----------
  function renumber() {
    let t = 0;
    const all = cards();
    all.forEach((card, i) => {
      const d = durOf(card);
      card.dataset.index = i;
      const num = $("[data-role=num]", card);
      if (num)
        num.textContent = `${card.dataset.source === "upload" ? "คลิป" : "ฉาก"} ${i + 1}`;
      const range = $("[data-role=range]", card);
      if (range) range.textContent = `${t}s – ${t + d}s`;
      t += d;
      const [up, down] = $$(".clip-move button", card);
      if (up && !VG.active) up.disabled = i === 0;
      if (down && !VG.active) down.disabled = i === all.length - 1;
    });
  }
  function setDirty(v) {
    dirty = v;
    saveBtn.hidden = !v;
    status.textContent = v
      ? "ลำดับเปลี่ยนแล้ว — กด “บันทึกลำดับ” หรือ “รวมคลิปทั้งหมด”"
      : "";
  }
  async function saveOrder() {
    const r = await post(VG.clipsOrderUrl, {
      order: cards().map((c) => Number(c.dataset.sceneId)),
    });
    if (!r.ok) {
      toast(r.error || "บันทึกลำดับไม่สำเร็จ", "error");
      return false;
    }
    setDirty(false);
    return true;
  }
  list.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn || busy) return;
    const card = btn.closest(".vp-scene");
    const act = btn.dataset.act;
    if (act === "up" && card.previousElementSibling) {
      list.insertBefore(card, card.previousElementSibling);
      renumber();
      setDirty(true);
    } else if (act === "down" && card.nextElementSibling) {
      list.insertBefore(card.nextElementSibling, card);
      renumber();
      setDirty(true);
    } else if (act === "remove") {
      if (!confirm("ลบคลิปนี้ออกจากงาน? ไฟล์ที่อัปโหลดจะถูกลบด้วย")) return;
      if (dirty && !(await saveOrder())) return;
      const r = await post(
        `${VG.clipDeleteBase}${card.dataset.sceneId}/delete/`,
      );
      if (!r.ok) return toast(r.error || "ลบไม่สำเร็จ", "error");
      location.reload();
    }
  });
  saveBtn.addEventListener("click", async () => {
    if (await saveOrder()) {
      toast("บันทึกลำดับแล้ว");
      location.reload();
    }
  });
  window.addEventListener("beforeunload", (e) => {
    if (dirty) {
      e.preventDefault();
      e.returnValue = "";
    }
  });

  // ---------- รวมคลิป ----------
  // ถามผู้ใช้เมื่อแผนตัดต่อ AI ไม่ตรงกับคลิปปัจจุบัน → "keep" | "drop" | null (ยกเลิก)
  function askPlan(info) {
    const modal = $("#planConfirm");
    if (!modal) return Promise.resolve(null);
    const why = [];
    if (info.reordered) why.push("ลำดับคลิปเปลี่ยนไป");
    if (info.added) why.push(`มีคลิปใหม่ ${info.added} คลิป`);
    if (info.missing) why.push(`คลิปในแผนหายไป ${info.missing} คลิป`);
    let text = (why.length ? why.join(", ") : "คลิปเปลี่ยนไป") + "หลังจากสั่งใช้แผนตัดต่อ AI ครั้งล่าสุด";
    text += info.can_keep
      ? " — ใช้แผนเดิมจะได้วิดีโอแบบเดิม" + (info.added ? " (คลิปใหม่จะไม่อยู่ในวิดีโอ)" : "") + " ส่วนรวมตามลำดับที่เห็นจะยกเลิกแผนนี้"
      : " — ใช้แผนเดิมไม่ได้แล้ว ถ้ารวมต่อ แผนนี้จะถูกยกเลิก";
    $("#planConfirmText").textContent = text;
    $("#planKeep").hidden = !info.can_keep;
    modal.classList.add("open");
    modal.setAttribute("aria-hidden", "false");
    return new Promise((resolve) => {
      const done = (v) => {
        modal.classList.remove("open");
        modal.setAttribute("aria-hidden", "true");
        modal.removeEventListener("click", onClick);
        document.removeEventListener("keydown", onKey);
        resolve(v || null);
      };
      const onClick = (e) => {
        const b = e.target.closest("[data-plan-choice]");
        if (b) done(b.dataset.planChoice);
      };
      const onKey = (e) => {
        if (e.key === "Escape") done(null);
      };
      modal.addEventListener("click", onClick);
      document.addEventListener("keydown", onKey);
      (info.can_keep ? $("#planKeep") : $("[data-plan-choice=drop]", modal)).focus();
    });
  }

  mergeBtn.addEventListener("click", async () => {
    if (busy) return;
    if (!confirm(`รวม ${cards().length} คลิปตามลำดับที่เห็นเป็นวิดีโอเดียว?`))
      return;
    busy = true;
    mergeBtn.disabled = true;
    if (dirty && !(await saveOrder())) {
      busy = false;
      mergeBtn.disabled = false;
      return;
    }
    let r = await post(VG.mergeUrl);
    if (!r.ok && r.needs_confirm) {
      // แผนตัดต่อ AI ไม่ตรงกับคลิปแล้ว → ให้ผู้ใช้เลือกก่อน (ไม่ทิ้งแผนเงียบ ๆ)
      const choice = await askPlan(r);
      if (!choice) {
        busy = false;
        mergeBtn.disabled = false;
        return;
      }
      r = await post(VG.mergeUrl, { edit_plan: choice });
    }
    if (!r.ok) {
      busy = false;
      mergeBtn.disabled = false;
      return toast(r.error || "รวมคลิปไม่สำเร็จ", "error");
    }
    if (window.__vgCheckBadge) window.__vgCheckBadge();
    location.reload();
  });

  // ---------- อัปโหลด ----------
  function upload(files) {
    if (busy || VG.active) return;
    files = [...files];
    if (!files.length) return;
    if (files.length > VG.maxFiles)
      return toast(`อัปโหลดได้ครั้งละไม่เกิน ${VG.maxFiles} ไฟล์`, "error");
    const bad = files.find(
      (f) => !EXTS.some((x) => f.name.toLowerCase().endsWith(x)),
    );
    if (bad)
      return toast(
        `ไฟล์ ${bad.name} ไม่รองรับ (MP4, MOV, MKV, WebM, M4V)`,
        "error",
      );
    busy = true;
    drop.classList.add("busy");
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f));
    const xhr = new XMLHttpRequest();
    xhr.open("POST", VG.clipsUploadUrl);
    xhr.setRequestHeader("X-CSRFToken", VG.csrf);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable)
        status.textContent = `กำลังอัปโหลด ${files.length} ไฟล์… ${Math.round((e.loaded / e.total) * 100)}%`;
    };
    xhr.upload.onload = () => {
      status.textContent = "กำลังตรวจไฟล์วิดีโอ…";
    };
    xhr.onload = () => {
      let d = {};
      try {
        d = JSON.parse(xhr.responseText);
      } catch (_) {}
      busy = false;
      drop.classList.remove("busy");
      if (xhr.status >= 200 && xhr.status < 300 && d.ok) {
        toast(`เพิ่ม ${d.count} คลิปแล้ว`);
        location.reload();
      } else {
        status.textContent = "";
        toast(
          d.error ||
            (xhr.status === 413 ? "ไฟล์ใหญ่เกินไป" : "อัปโหลดไม่สำเร็จ"),
          "error",
        );
      }
    };
    xhr.onerror = () => {
      busy = false;
      drop.classList.remove("busy");
      status.textContent = "";
      toast("อัปโหลดไม่สำเร็จ (เครือข่าย)", "error");
    };
    xhr.send(fd);
  }
  drop.addEventListener("click", () => {
    if (!VG.active && !busy) input.click();
  });
  input.addEventListener("change", () => {
    upload(input.files);
    input.value = "";
  });
  ["dragenter", "dragover"].forEach((ev) =>
    drop.addEventListener(ev, (e) => {
      e.preventDefault();
      if (!VG.active) drop.classList.add("drag");
    }),
  );
  ["dragleave", "drop"].forEach((ev) =>
    drop.addEventListener(ev, (e) => {
      e.preventDefault();
      drop.classList.remove("drag");
    }),
  );
  drop.addEventListener("drop", (e) => upload(e.dataTransfer.files));
  drop.addEventListener("submit", (e) => e.preventDefault());

  renumber();
})();
