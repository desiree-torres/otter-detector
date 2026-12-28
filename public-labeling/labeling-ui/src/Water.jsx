import { useEffect, useRef, useState } from "react";
import { supabase, api, frameUrl } from "./supabase";
import SessionGate from "./SessionGate";
import "./App.css";
import "./Water.css";

const OPTIONS = [
  { value: "visible", label: "Water visible", keys: ["1", "w"], hint: "1 / W" },
  { value: "partial", label: "Partly visible", keys: ["2", "p"], hint: "2 / P" },
  { value: "none", label: "No water", keys: ["3", "n"], hint: "3 / N" },
];
const UNDO_MS = 10 * 60 * 1000; // the server refuses undo after 10 minutes
const STATS_EVERY = 20; // tags between full stats refreshes
const ME_EVERY = 10;

// Load a frame's image, resolving once it can be shown instantly.
function loadFrame(data) {
  return new Promise((resolve, reject) => {
    const img = new window.Image();
    img.onload = () => resolve({ data, img });
    img.onerror = reject;
    img.src = frameUrl(data.storage_path);
  });
}

async function fetchFrame(exclude) {
  const res = await api.get("/api/water/next", { params: { exclude: exclude.join(",") } });
  return res.data.id ? loadFrame(res.data) : null;
}

export default function Water() {
  return (
    <SessionGate>
      <Tagger />
    </SessionGate>
  );
}

function Tagger() {
  const [frame, setFrame] = useState(null); // { data, img }
  const [allDone, setAllDone] = useState(false);
  const [busy, setBusy] = useState(false);
  const [chosen, setChosen] = useState(null);
  const [error, setError] = useState("");
  const [stats, setStats] = useState(null);
  const [me, setMe] = useState(null);
  const [canUndo, setCanUndo] = useState(false);
  const [viewport, setViewport] = useState({ w: 0, h: 0 });

  const areaRef = useRef(null);
  const shownAt = useRef(0); // when the current frame appeared
  const frameRef = useRef(null);
  const busyRef = useRef(false);
  const lastRef = useRef(null); // { frame, at } of the last tag, for undo
  const prefetchRef = useRef(null);
  const taggedCount = useRef(0);
  const handlerRef = useRef(null);

  const refreshStats = () => api.get("/api/water/stats").then((r) => setStats(r.data)).catch(() => {});
  const refreshMe = () => api.get("/api/me").then((r) => setMe(r.data)).catch(() => {});

  const show = (f) => {
    frameRef.current = f;
    shownAt.current = Date.now();
    setFrame(f);
    setAllDone(false);
    // Warm the next frame while this one is on screen; never the one being shown.
    prefetchRef.current = fetchFrame([f.data.id]).catch(() => null);
  };

  const advance = async () => {
    const pending = prefetchRef.current;
    prefetchRef.current = null;
    let next = pending ? await pending : null;
    try {
      if (!next) next = await fetchFrame(frameRef.current ? [frameRef.current.data.id] : []);
    } catch {
      setError("Couldn't load the next frame. Check your connection and refresh.");
      return;
    }
    if (!next) {
      frameRef.current = null;
      setFrame(null);
      setAllDone(true);
      return;
    }
    show(next);
  };

  useEffect(() => {
    // Deferred so the first state updates don't happen synchronously in the effect.
    queueMicrotask(() => {
      advance();
      refreshStats();
      refreshMe();
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const tag = async (visibility) => {
    const cur = frameRef.current;
    if (!cur || busyRef.current) return; // ignore input while a request is in flight
    busyRef.current = true;
    setBusy(true);
    setError("");
    setChosen(visibility);
    setTimeout(() => setChosen(null), 150);
    let saved = false;
    try {
      await api.post("/api/water/tag", {
        image_id: cur.data.id,
        visibility,
        duration_ms: Date.now() - shownAt.current,
      });
      saved = true;
    } catch (err) {
      // 409 = someone else tagged it first; just move on.
      if (err.response?.status !== 409) {
        setError("That tag didn't save. Please try again.");
        busyRef.current = false;
        setBusy(false);
        return;
      }
    }
    if (saved) {
      lastRef.current = { frame: cur, at: Date.now() };
      setCanUndo(true);
      setStats((s) => s && {
        ...s,
        tagged: s.tagged + 1,
        untagged: Math.max(s.untagged - 1, 0),
        pools: {
          ...s.pools,
          [visibility]: {
            tagged: s.pools[visibility].tagged + 1,
            with_otter_labels: s.pools[visibility].with_otter_labels + (cur.data.is_labeled ? 1 : 0),
          },
        },
      });
      setMe((m) => m && { ...m, water_tags: m.water_tags + 1, water_tags_today: m.water_tags_today + 1 });
      taggedCount.current += 1;
      if (taggedCount.current % STATS_EVERY === 0) refreshStats();
      if (taggedCount.current % ME_EVERY === 0) refreshMe();
    }
    await advance();
    busyRef.current = false;
    setBusy(false);
  };

  const undo = async () => {
    const last = lastRef.current;
    if (!last || busyRef.current) return;
    setError("");
    if (Date.now() - last.at > UNDO_MS) {
      lastRef.current = null;
      setCanUndo(false);
      setError("Too late to undo.");
      return;
    }
    busyRef.current = true;
    setBusy(true);
    try {
      await api.delete(`/api/water/tag/${last.frame.data.id}`);
      lastRef.current = null;
      setCanUndo(false);
      show(last.frame);
      refreshStats();
      refreshMe();
    } catch (err) {
      if (err.response?.status === 403 || err.response?.status === 404) {
        lastRef.current = null;
        setCanUndo(false);
        setError("Too late to undo.");
      } else {
        setError("Couldn't undo. Please try again.");
      }
    }
    busyRef.current = false;
    setBusy(false);
  };

  // Keys run the same handlers as the buttons.
  useEffect(() => {
    handlerRef.current = (e) => {
      if (e.repeat || e.ctrlKey || e.metaKey || e.altKey) return;
      const t = e.target;
      if (t && (["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName) || t.isContentEditable)) return;
      const key = e.key.toLowerCase();
      const opt = OPTIONS.find((o) => o.keys.includes(key));
      if (opt) {
        e.preventDefault();
        tag(opt.value);
      } else if (key === "z" || key === "backspace") {
        e.preventDefault();
        undo();
      }
    };
  });
  useEffect(() => {
    const onKey = (e) => handlerRef.current?.(e);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Fit the frame to the viewport, leaving room for the buttons.
  useEffect(() => {
    const el = areaRef.current;
    if (!el) return;
    const update = () => setViewport({ w: el.clientWidth, h: window.innerHeight });
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    window.addEventListener("resize", update);
    return () => {
      ro.disconnect();
      window.removeEventListener("resize", update);
    };
  }, [frame]);

  const RESERVED_H = viewport.w < 600 ? 400 : 330; // header + buttons + stats
  const scale = frame && viewport.w
    ? Math.min(
        viewport.w / frame.img.width,
        Math.max(viewport.h - RESERVED_H, 160) / frame.img.height,
      )
    : 0;

  const header = (
    <div className="header">
      <div className="brand">🌊 Water tagging</div>
      <div className="header-right">
        {me && <span className="water-count"><b>{me.water_tags}</b> tagged · <b>{me.hours}</b> hrs</span>}
        <a className="btn-about" href="/">Otter labeling</a>
        <button className="btn-logout" onClick={() => supabase.auth.signOut()}>Log out</button>
      </div>
    </div>
  );

  if (allDone) {
    return (
      <div className="app">
        {header}
        <div className="done-card">
          <h2>All frames tagged 🎉</h2>
          <p>Thank you! More frames are added when new footage is cut.</p>
          <button className="btn-submit" onClick={() => { setAllDone(false); advance(); }}>Check again</button>
        </div>
      </div>
    );
  }

  if (!frame) {
    return <div className="app">{header}<p className="loading">{error || "Loading frame…"}</p></div>;
  }

  return (
    <div className="app">
      {header}
      <div className="instructions">
        <p>How much <b>water</b> can you see? Pick one (click or press the key).</p>
      </div>

      <div className="canvas-area" ref={areaRef}>
        {scale > 0 && (
          <div className="canvas-wrapper">
            <img
              src={frame.img.src}
              alt="Otter-cam frame"
              width={Math.round(frame.img.width * scale)}
              height={Math.round(frame.img.height * scale)}
              draggable={false}
            />
          </div>
        )}
      </div>

      <div className="water-buttons">
        {OPTIONS.map((o) => (
          <button
            key={o.value}
            className={`water-btn water-${o.value}${chosen === o.value ? " chosen" : ""}`}
            onClick={() => tag(o.value)}
            disabled={busy}
          >
            <span className="water-label">{o.label}</span>
            <kbd>{o.hint}</kbd>
          </button>
        ))}
      </div>
      <div className="water-meta">
        <button className="btn-ghost water-undo" onClick={undo} disabled={busy || !canUndo} title="Undo your last tag (Z or Backspace)">
          Undo <kbd>Z</kbd>
        </button>
        <span className="water-help">Keys: 1/W visible · 2/P partly · 3/N none · Z undo</span>
      </div>
      {stats && (
        <p className="water-stats">
          Tagged so far: {OPTIONS.map((o) => `${o.label} ${stats.pools[o.value].tagged}`).join(" · ")} · {stats.untagged} left
        </p>
      )}
      {error && <p className="inline-error">{error}</p>}
    </div>
  );
}
