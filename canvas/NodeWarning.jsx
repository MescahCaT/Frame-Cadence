import React, {useCallback, useEffect, useId, useLayoutEffect, useRef, useState} from "react";
import {createPortal} from "react-dom";

export function NodeWarning({title, issues, onLocate}) {
  const trigger = useRef(null);
  const bubble = useRef(null);
  const timer = useRef(null);
  const pinned = useRef(false);
  const headingId = useId();
  const [open, setOpen] = useState(false);
  const [position, setPosition] = useState(null);

  function cancelHide() {
    clearTimeout(timer.current);
  }

  function show() {
    cancelHide();
    setOpen(true);
  }

  function hideSoon() {
    cancelHide();
    if (!pinned.current) timer.current = setTimeout(() => setOpen(false), 180);
  }

  function close(restoreFocus = false) {
    cancelHide();
    pinned.current = false;
    if (restoreFocus) trigger.current?.focus();
    setOpen(false);
  }

  const place = useCallback(() => {
    if (!trigger.current || !bubble.current) return;
    const anchor = trigger.current.getBoundingClientRect();
    const width = Math.min(320, window.innerWidth - 24);
    const height = Math.min(bubble.current.offsetHeight, window.innerHeight - 32);
    const left = Math.max(12, Math.min(anchor.right - width, window.innerWidth - width - 12));
    const above = window.innerHeight - anchor.bottom - 20 < height && anchor.top > height + 20;
    const top = Math.max(12, Math.min(above ? anchor.top - height - 10 : anchor.bottom + 10,
      window.innerHeight - height - 12));
    const arrow = Math.max(18, Math.min(anchor.left + anchor.width / 2 - left, width - 18));
    setPosition(previous => previous?.left === left && previous?.top === top &&
      previous?.width === width && previous?.arrow === arrow && previous?.above === above ? previous :
      {left, top, width, arrow, above});
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    place();
    const observer = new ResizeObserver(place);
    observer.observe(bubble.current);
    observer.observe(trigger.current);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    window.addEventListener("pointermove", place);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      window.removeEventListener("pointermove", place);
    };
  }, [open, place]);

  useEffect(() => {
    if (!open) return;
    const outside = event => {
      if (!trigger.current?.contains(event.target) && !bubble.current?.contains(event.target)) close();
    };
    const escape = event => {
      if (event.key === "Escape") {event.preventDefault(); event.stopPropagation(); close(true);}
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape, true);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape, true);
    };
  }, [open]);

  useEffect(() => {if (!issues.length) close();}, [issues.length]);
  useEffect(() => () => clearTimeout(timer.current), []);

  if (!issues.length) return null;
  return <>
    <button ref={trigger} type="button" className="node-warning-trigger nodrag nopan"
      aria-label={`查看${title}的${issues.length}个问题`} aria-expanded={open}
      aria-controls={open ? headingId + "-bubble" : undefined}
      onPointerEnter={show} onPointerLeave={hideSoon} onFocus={show}
      onBlur={event => {
        if (!bubble.current?.contains(event.relatedTarget)) hideSoon();
      }}
      onClick={event => {
        event.stopPropagation();
        if (pinned.current) close();
        else {pinned.current = true; show();}
      }}>
      <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M10.6 3.5a1.6 1.6 0 0 1 2.8 0l8.2 14.6a1.6 1.6 0 0 1-1.4 2.4H3.8a1.6 1.6 0 0 1-1.4-2.4Z"
          fill="#facc15" stroke="#713f12" strokeWidth="1.2" />
        <path d="M12 8v5.5" stroke="#171717" strokeWidth="2.4" strokeLinecap="round" />
        <circle cx="12" cy="17" r="1.3" fill="#171717" />
      </svg>
    </button>
    {open && createPortal(<section ref={bubble} id={headingId + "-bubble"}
      role="region" aria-labelledby={headingId}
      className={"node-warning-bubble nodrag nopan" + (position?.above ? " above" : "")}
      style={{left: position?.left, top: position?.top, width: position?.width,
        visibility: position ? "visible" : "hidden", "--warning-arrow": `${position?.arrow ?? 20}px`}}
      onPointerEnter={cancelHide} onPointerLeave={hideSoon} onFocus={cancelHide}
      onBlur={event => {
        if (!bubble.current?.contains(event.relatedTarget) && event.relatedTarget !== trigger.current) hideSoon();
      }} onClick={event => event.stopPropagation()}>
      <header><strong id={headingId}>{title}有 {issues.length} 个问题</strong>
        <button type="button" aria-label="关闭节点提示" onClick={() => close(true)}>×</button></header>
      <ul>{issues.map((issue, index) => <li key={`${issue.field || "node"}-${index}`}>
        <p>{issue.message}</p>
        {onLocate && <button type="button" onClick={() => {close(); onLocate(issue.field);}}>去修改</button>}
      </li>)}</ul>
    </section>, document.body)}
  </>;
}
