import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Placement Capture · ViewSense",
  description: "Find, verify, and capture a specific ViewSense publisher placement.",
};

export default function SitesLayout({ children }: { children: React.ReactNode }) {
  return children;
}
