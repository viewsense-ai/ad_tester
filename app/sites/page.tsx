import Link from "next/link";
import SiteChecker from "@/components/SiteChecker";

export default function SitesPage() {
  return (
    <main className="capture-page">
      <header className="capture-navigation">
        <Link href="/sites" className="capture-brand">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/viewsense-mark.svg" alt="" width="30" height="30" /><span>ViewSense<span>Capture studio</span></span>
        </Link>
        <nav aria-label="Main navigation"><Link href="/">Ad Tag Taster</Link><Link href="/sites" aria-current="page">Site Checks</Link></nav>
      </header>
      <div className="capture-page-heading"><div><p className="capture-eyebrow">Your placement. In view.</p><h1>Placement capture<span>.</span></h1><p>Find your ads. Capture the proof. Keep everything in one place.</p></div><span className="capture-heading-label">SCREENSHOTS & VIDEO</span></div>
      <SiteChecker />
    </main>
  );
}
