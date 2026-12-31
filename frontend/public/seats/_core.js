/* Two helpers the classic editors and decks share: BGWS (post, esc, toast) and
 * SaveState, the persistent "saved / unsaved" indicator. The seat screens
 * themselves are React (frontend/src/shell/seats/). */
(function () {
  const BGWS = {
    async post(path, body) {
      const r = await fetch(path, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      return r.json().catch(() => ({ ok: r.ok }));
    },
    esc(s) {
      return String(s == null ? "" : s).replace(/[&<>"']/g, c =>
        ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    },
    /* `bad` is TRUTHY-FOR-FAILURE, but half the callers in this app say
     * toast(msg, "ok") meaning SUCCESS — the three editors all do, through
     * their local `say(m, k)` helper. A bare truthiness test paints those
     * green-intent messages red. So the success words are recognised
     * explicitly and everything else keeps the old meaning. */
    toast(msg, bad) {
      if (bad === "ok" || bad === "good" || bad === "success") bad = false;
      let t = document.getElementById("bgws-toast");
      if (!t) {
        t = document.createElement("div"); t.id = "bgws-toast";
        t.style.cssText = "position:fixed;bottom:18px;left:50%;transform:translateX(-50%);z-index:9999;padding:9px 16px;border-radius:10px;font-size:13px;box-shadow:0 6px 24px rgba(0,0,0,.4);transition:opacity .3s";
        document.body.appendChild(t);
      }
      t.style.background = "var(--plate2)";
      t.style.color = bad ? "var(--bad)" : "var(--good)";
      t.style.border = "1px solid " + (bad ? "var(--bad)" : "var(--good)");
      t.textContent = msg; t.style.opacity = "1";
      clearTimeout(t._to); t._to = setTimeout(() => { t.style.opacity = "0"; }, 2600);
    },
  };
  window.BGWS = BGWS;

  /* ---- SaveState: is my work on disk, or is it not? -----------------------
   *
   * THE COMPLAINT THIS ANSWERS: "there is zero feedback in saving in any of
   * the editors."
   *
   * The toast is not the bug. It fires, it renders, it says the right thing.
   * It is simply the wrong instrument for this: `.toasts` is fixed to the
   * bottom-right corner and lives for 2.6 seconds, and in the sprite editor or
   * the 3D viewer the eye is on the canvas in the middle of the screen. A
   * small flash in the far corner is indistinguishable from nothing happening,
   * which is exactly the report.
   *
   * The real gap is that a TRANSITION was the only signal and there was no
   * STATE. All three editors track `dirty` and barely render it — modeledit
   * appends a " *" to the filename, spriteedit shows a word, audiolab a chip
   * with no time on it — so between toasts an editor looks identical whether
   * the work is on disk or not, and the only way to know was to have caught a
   * 2.6-second corner flash. "Saved" with no "when" is barely better: it is
   * true of a file saved four seconds ago and of one saved before forty edits.
   *
   * So: one persistent indicator, mounted in the editor's own toolbar directly
   * above the canvas rather than at the edge of the page, carrying all five
   * states a save actually has — never written / unsaved / saving / saved when
   * / failed why. The toast keeps the transition; this holds the state.
   *
   * Usage, from anywhere (this file loads before every editor):
   *   SaveState.set("me-save-state", { state: "dirty" });
   *   SaveState.set(el, { state: "saved" });               // stamps `at` for you
   *   SaveState.set(el, { state: "error", detail: msg });
   *
   * The relative time re-renders on a 10s ticker, so "saved just now" becomes
   * "saved 4m ago" without the editor having to repaint anything.
   */
  const SaveState = {
    _els: new Set(),
    _timer: 0,

    set(host, o) {
      const el = typeof host === "string" ? document.getElementById(host) : host;
      if (!el) return;
      const next = Object.assign({}, el._svst || {}, o || {});
      // A save that just landed stamps itself; a caller may still pass `at`
      // (restoring a session, say) and keep it.
      if (o && o.state === "saved" && o.at == null) next.at = Date.now();
      if (o && o.state && o.state !== "error") next.detail = (o.detail || "");
      el._svst = next;
      this._els.add(el);
      this._paint(el);
      if (!this._timer) {
        this._timer = setInterval(() => {
          this._els.forEach(x => {
            if (!x.isConnected) { this._els.delete(x); return; }
            this._paint(x);
          });
        }, 10000);
      }
    },

    // How long ago, in the units a person actually cares about while editing.
    since(ms) {
      const s = Math.max(0, (Date.now() - (Number(ms) || 0)) / 1000);
      if (s < 20) return "just now";
      if (s < 90) return Math.round(s) + "s ago";
      if (s < 5400) return Math.round(s / 60) + "m ago";
      return Math.round(s / 3600) + "h ago";
    },

    _paint(el) {
      const st = el._svst || {};
      const state = st.state || "new";
      let label = "", sub = "";
      if (state === "dirty") {
        label = "Unsaved changes"; sub = st.detail || "Ctrl+S";
      } else if (state === "saving") {
        label = "Saving…"; sub = st.detail || "";
      } else if (state === "saved") {
        // A time AND a note: "Saved · 2 other tabs unsaved" is a different
        // fact from "Saved", and this file being clean does not make the
        // project clean.
        label = "Saved";
        sub = [st.at ? this.since(st.at) : "", st.detail || ""]
          .filter(Boolean).join(" · ");
      } else if (state === "error") {
        label = "Save failed"; sub = st.detail || "no reason recorded";
      } else {
        label = "Not saved yet"; sub = st.detail || "never written to disk";
      }
      // Called from paint loops that run on every stroke, so an unchanged
      // indicator must not re-enter the DOM — replacing innerHTML restarts the
      // dot's animation, and a pulse that resets 60 times a second is a solid
      // dot that tells you nothing.
      const sig = state + "|" + label + "|" + sub;
      if (sig === el._svstSig) return;
      el._svstSig = sig;
      el.className = "svst s-" + state;
      el.setAttribute("role", "status");
      el.title = label + (sub ? " - " + sub : "");
      el.innerHTML = '<span class="svst-dot"></span><b class="svst-l">' +
        BGWS.esc(label) + "</b>" +
        (sub ? '<span class="svst-w">' + BGWS.esc(sub) + "</span>" : "");
    },
  };
  window.SaveState = SaveState;
})();
