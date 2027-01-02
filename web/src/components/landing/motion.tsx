"use client";

import { useRef } from "react";
import { gsap, MOTION, SplitText, useGSAP } from "./gsap";

/**
 * The page's animations, found by data attributes so the page itself stays a server component.
 * data-hero: the opening sequence. data-reveal: a block that plays when scrolled to, its data-item
 * children one after another and its data-bar children filling. data-tilt: turns to face the reader.
 */
export function LandingMotion({ children }: { children: React.ReactNode }) {
  const root = useRef<HTMLDivElement>(null);

  useGSAP(
    () => {
      gsap.matchMedia().add(MOTION, () => {
        const q = gsap.utils.selector(root);

        SplitText.create(q("[data-hero=title]"), {
          type: "lines",
          mask: "lines",
          autoSplit: true, // splits again once the web font arrives or the width changes
          onSplit: (split) => {
            gsap.set(q("[data-hero=title]"), { autoAlpha: 1 });
            return gsap.from(split.lines, { yPercent: 110, duration: 0.9, stagger: 0.09, ease: "power4.out" });
          },
        });

        const shown = { autoAlpha: 1, x: 0, y: 0, scale: 1 };
        gsap
          .timeline({ defaults: { ease: "power3.out", duration: 0.6 } })
          .fromTo(q("[data-hero=text]"), { autoAlpha: 0, y: 14 }, { ...shown, stagger: 0.1 }, 0.35)
          .fromTo(q("[data-hero=thread]"), { autoAlpha: 0, y: 40, scale: 0.97 }, { ...shown, duration: 0.9 }, 0.2)
          .fromTo(q("[data-comment]"), { autoAlpha: 0, y: 16 }, { ...shown, stagger: 0.95 }, 0.9)
          .fromTo(q("[data-diff]"), { clipPath: "inset(0 100% 0 0)" }, { clipPath: "inset(0 0% 0 0)", duration: 0.7, stagger: 0.35, ease: "none" }, 1.25);

        gsap.to(q("[data-glow]"), { yPercent: 28, ease: "none", scrollTrigger: { start: 0, end: 700, scrub: true } });

        q("[data-reveal]").forEach((block: Element) => {
          const items = block.querySelectorAll("[data-item]");
          const bars = block.querySelectorAll("[data-bar]");
          const timeline = gsap.timeline({ scrollTrigger: { trigger: block, start: "top 82%", once: true } });
          timeline.from(block, { autoAlpha: 0, y: 32, duration: 0.7, ease: "power3.out" });
          if (items.length) timeline.from(items, { autoAlpha: 0, x: -12, duration: 0.4, stagger: 0.16 }, 0.3);
          if (bars.length) timeline.from(bars, { scaleX: 0, transformOrigin: "left", duration: 0.8, stagger: 0.1, ease: "power3.out" }, 0.3);
        });

        q("[data-tilt]").forEach((card: Element, i: number) => {
          gsap.fromTo(
            card,
            { rotateY: -34 + i * 4, rotateX: 12, scale: 0.9, transformPerspective: 900 },
            { rotateY: 0, rotateX: 0, scale: 1, ease: "none", scrollTrigger: { trigger: card, start: "top bottom", end: "top 45%", scrub: 0.6 } },
          );
        });

        gsap.fromTo(q("[data-wire]"), { xPercent: -100 }, { xPercent: 400, duration: 2.6, repeat: -1, ease: "none" });
      });
    },
    { scope: root },
  );

  return (
    <div ref={root} className="overflow-x-clip">
      {children}
    </div>
  );
}
