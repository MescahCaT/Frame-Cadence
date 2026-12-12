import React, {useLayoutEffect, useRef, useState} from "react";

const preferenceKey = "catswitch:canvas-workbench";

function preferences() {
  try {
    const value = JSON.parse(localStorage.getItem(preferenceKey));
    if (value && typeof value.collapsed === "boolean" &&
        Number.isFinite(value.x) && Number.isFinite(value.y)) return value;
  } catch {}
  return {x: 16, y: 16, collapsed: false};
}

export function FloatingWorkbench({children, status}) {
  const [settings, setSettings] = useState(preferences);
  const surface = useRef(null);
  const drag = useRef(null);
  const latest = useRef(settings);
  latest.current = settings;

  function contain(value) {
    const element = surface.current;
    const parent = element?.parentElement;
    if (!parent) return value;
    return {...value,
      x: Math.max(8, Math.min(value.x, Math.max(8, parent.clientWidth - element.offsetWidth - 8))),
      y: Math.max(8, Math.min(value.y, Math.max(8, parent.clientHeight - element.offsetHeight - 8)))};
  }

  function remember(value) {
    try {localStorage.setItem(preferenceKey, JSON.stringify(value));} catch {}
  }

  function move(value, save = false) {
    const next = contain(value);
    latest.current = next;
    setSettings(next);
    if (save) remember(next);
  }

  useLayoutEffect(() => {
    const resize = () => move(latest.current);
    const observer = new ResizeObserver(resize);
    observer.observe(surface.current);
    observer.observe(surface.current.parentElement);
    resize();
    return () => observer.disconnect();
  }, []);

  function finish(event) {
    if (!drag.current || drag.current.id !== event.pointerId) return;
    drag.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
    remember(latest.current);
  }

  return <aside ref={surface} className={"floating-workbench nodrag nopan nowheel" +
    (settings.collapsed ? " collapsed" : "")} aria-label="画布工作台"
    style={{left: settings.x, top: settings.y}}>
    <header className="workbench-heading">
      <div className="workbench-drag" role="button" tabIndex={0}
        aria-label="移动工作台，使用方向键微调位置" title="拖动移动；方向键微调"
        onPointerDown={event => {
          if (event.button !== 0) return;
          event.preventDefault();
          drag.current = {id: event.pointerId, x: event.clientX, y: event.clientY, origin: latest.current};
          event.currentTarget.setPointerCapture(event.pointerId);
        }}
        onPointerMove={event => {
          const active = drag.current;
          if (!active || active.id !== event.pointerId) return;
          move({...active.origin, x: active.origin.x + event.clientX - active.x,
            y: active.origin.y + event.clientY - active.y});
        }} onPointerUp={finish} onPointerCancel={finish}
        onKeyDown={event => {
          const step = event.shiftKey ? 40 : 10;
          const delta = {ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step]}[event.key];
          if (!delta) return;
          event.preventDefault(); event.stopPropagation();
          move({...latest.current, x: latest.current.x + delta[0], y: latest.current.y + delta[1]}, true);
        }}>
        <svg width="14" height="18" viewBox="0 0 14 18" fill="currentColor" aria-hidden="true">
          {[4, 9, 14].flatMap(y => [4, 10].map(x => <circle key={x + ":" + y} cx={x} cy={y} r="1.4" />))}
        </svg>
        <span><strong>工具</strong></span>
      </div>
      <button type="button" className="workbench-toggle" aria-expanded={!settings.collapsed}
        aria-label={settings.collapsed ? "展开工作台" : "收起工作台"}
        title={settings.collapsed ? "展开工作台" : "收起工作台"}
        onClick={() => move({...latest.current, collapsed: !latest.current.collapsed}, true)}>
        <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
          <path d={settings.collapsed ? "M5 7.5 10 12.5 15 7.5" : "M5 12.5 10 7.5 15 12.5"} />
        </svg>
      </button>
    </header>
    {status}
    <div className="workbench-body" hidden={settings.collapsed}>{children}</div>
  </aside>;
}
