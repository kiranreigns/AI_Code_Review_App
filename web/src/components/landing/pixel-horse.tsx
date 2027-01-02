"use client";

import { useRef } from "react";
import { HORSE } from "@/components/logo";
import { gsap, MOTION, useGSAP } from "./gsap";

const CELL = 0.85; // grid step, in the mark's 32 units

/** The mark, built out of square pixels that gather as it scrolls into view. */
export function PixelHorse({ className }: { className?: string }) {
  const canvas = useRef<HTMLCanvasElement>(null);

  useGSAP(() => {
    const node = canvas.current!;
    const context = node.getContext("2d")!;
    const shape = new Path2D(HORSE);
    const pixels: { x: number; y: number; dx: number; dy: number; alpha: number }[] = [];
    // A fixed pattern rather than Math.random, so it looks the same on every visit.
    const noise = (n: number) => (((Math.sin(n * 12.9898) * 43758.5453) % 1) + 1) % 1;
    for (let y = 4; y < 27; y += CELL) {
      for (let x = 6; x < 26; x += CELL) {
        if (!context.isPointInPath(shape, x + CELL / 2, y + CELL / 2) || Math.hypot(x - 15.6, y - 11.6) < 1.3) continue;
        const n = pixels.length;
        pixels.push({ x, y, dx: (noise(n) - 0.5) * 30, dy: (noise(n + 7) - 0.5) * 30, alpha: 0.45 + noise(n + 3) * 0.55 });
      }
    }
    const progress = { value: 1 };
    function draw() {
      const ratio = window.devicePixelRatio || 1;
      const size = node.clientWidth;
      if (node.width !== size * ratio) node.width = node.height = size * ratio;
      const unit = node.width / 32;
      context.clearRect(0, 0, node.width, node.height);
      context.fillStyle = getComputedStyle(node).color;
      const away = 1 - progress.value;
      for (const p of pixels) {
        context.globalAlpha = p.alpha * (0.15 + 0.85 * progress.value);
        context.fillRect((p.x + p.dx * away) * unit, (p.y + p.dy * away) * unit, CELL * unit * 0.72, CELL * unit * 0.72);
      }
    }
    gsap.matchMedia().add(MOTION, () => {
      gsap.fromTo(progress, { value: 0 }, { value: 1, ease: "none", onUpdate: draw, scrollTrigger: { trigger: node, start: "top bottom", end: "bottom 85%", scrub: 0.8 } });
    });
    draw();
    // The colour comes from the theme, and the size from the layout.
    const theme = new MutationObserver(draw);
    theme.observe(document.documentElement, { attributeFilter: ["class"] });
    const resize = new ResizeObserver(draw);
    resize.observe(node);
    return () => {
      theme.disconnect();
      resize.disconnect();
    };
  });

  return <canvas ref={canvas} aria-hidden="true" className={className} />;
}
