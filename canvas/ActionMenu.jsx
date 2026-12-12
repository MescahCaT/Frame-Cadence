import React, {useEffect, useRef, useState} from "react";

export function ActionMenu({label, children}) {
  const root = useRef(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    const menu = root.current, panel = menu.querySelector(".action-menu-items");
    const rect = menu.querySelector("summary").getBoundingClientRect();
    panel.style.left = Math.max(8, Math.min(rect.right - panel.offsetWidth, innerWidth - panel.offsetWidth - 8)) + "px";
    panel.style.top = (rect.bottom + panel.offsetHeight + 8 <= innerHeight ? rect.bottom + 4 : Math.max(8, rect.top - panel.offsetHeight - 4)) + "px";
    const close = event => {
      if (event.type === "pointerdown" && menu.contains(event.target)) return;
      if (event.type === "scroll" && panel.contains(event.target)) return;
      if (event.type === "keydown") {
        if (event.key !== "Escape") return;
        event.preventDefault(); event.stopPropagation(); menu.querySelector("summary").focus();
      }
      menu.open = false;
    };
    document.addEventListener("pointerdown", close, true);
    document.addEventListener("keydown", close, true);
    window.addEventListener("resize", close);
    window.addEventListener("scroll", close, true);
    return () => {
      document.removeEventListener("pointerdown", close, true);
      document.removeEventListener("keydown", close, true);
      window.removeEventListener("resize", close);
      window.removeEventListener("scroll", close, true);
    };
  }, [open]);
  return <details ref={root} className="action-menu" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary title={label} aria-label={label}><span aria-hidden="true">⋯</span></summary>
    <div className="action-menu-items" onClick={event => {
      if (event.target.closest("button,a")) root.current.open = false;
    }}>{children}</div>
  </details>;
}
