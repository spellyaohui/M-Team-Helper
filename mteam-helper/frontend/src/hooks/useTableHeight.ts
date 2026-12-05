import { useEffect, useRef, useState } from 'react';

/** 根据容器高度计算表格 scroll.y（留出表头与边距） */
export function useTableHeight(offset = 120, minHeight = 200) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [tableHeight, setTableHeight] = useState(minHeight);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const update = () => {
      const h = el.clientHeight - offset;
      setTableHeight(Math.max(minHeight, h));
    };

    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [offset, minHeight]);

  return { containerRef, tableHeight };
}
