"use client";

import { useGSAP } from "@gsap/react";
import gsap from "gsap";
import { useRef } from "react";

gsap.registerPlugin(useGSAP);

/** A number that counts up to its value when it appears or changes. */
export function CountUp({ value }: { value: number }) {
  const ref = useRef<HTMLSpanElement>(null);
  useGSAP(
    () => {
      gsap.matchMedia().add("(prefers-reduced-motion: no-preference)", () => {
        gsap.from(ref.current, { textContent: 0, snap: { textContent: 1 }, duration: 0.6, ease: "power3.out" });
      });
    },
    { dependencies: [value], revertOnUpdate: true },
  );
  return <span ref={ref}>{value}</span>;
}
