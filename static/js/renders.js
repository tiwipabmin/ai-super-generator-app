/* วิดีโอที่ตัดต่อเสร็จ — ใช้ทั้งหน้าประวัติรวมและส่วนประวัติในหน้างาน */
(function () {
  const player = document.getElementById("vhPlayer");
  if (!player) return;
  const video = player.querySelector("video");

  function open(card) {
    document.getElementById("vhPlayerTitle").textContent = card.dataset.title;
    document.getElementById("vhPlayerDownload").href =
      card.dataset.src + "?download=1";
    video.src = card.dataset.src;
    player.showModal();
    video.play().catch(() => {});
  }

  async function remove(card, btn) {
    if (!confirm(`ลบ “${card.dataset.title}” ถาวร? ไฟล์วิดีโอจะถูกลบและกู้คืนไม่ได้`))
      return;
    btn.disabled = true;
    try {
      const res = await fetch(btn.dataset.url, {
        method: "POST",
        headers: { "X-CSRFToken": player.dataset.csrf },
        credentials: "same-origin",
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.error || "ลบไม่สำเร็จ");
      location.reload();
    } catch (e) {
      btn.disabled = false;
      alert(e.message);
    }
  }

  document.addEventListener("click", (e) => {
    const btn = e.target.closest(".vh-card [data-act]");
    if (!btn) return;
    const card = btn.closest(".vh-card");
    if (btn.dataset.act === "play") open(card);
    else remove(card, btn);
  });
  document
    .getElementById("vhPlayerClose")
    .addEventListener("click", () => player.close());
  player.addEventListener("click", (e) => {
    if (e.target === player) player.close(); // คลิกพื้นหลัง
  });
  player.addEventListener("close", () => {
    video.pause();
    video.removeAttribute("src");
    video.load();
  });

  // วิดีโอที่มีก่อนระบบประวัติไม่มีความยาวในฐานข้อมูล → อ่านจากไฟล์
  document.querySelectorAll(".vh-thumb video").forEach((v) => {
    const show = () => {
      const label = v.parentElement.querySelector(".vh-dur");
      if (!label.hidden || !Number.isFinite(v.duration)) return;
      const s = Math.max(1, Math.round(v.duration));
      label.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
      label.hidden = false;
    };
    if (v.readyState >= 1) show();
    else v.addEventListener("loadedmetadata", show);
  });
})();
