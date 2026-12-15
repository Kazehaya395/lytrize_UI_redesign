/**
 * Central configuration for the Lytrize official website.
 * Update placeholder URLs (LinkedIn, release binaries, video tutorials, screenshots)
 * here without editing any HTML page.
 */
window.LYTRIZE_CONFIG = {
  brand: {
    name: "Lytrize",
    subtitle: "Analytics Desktop",
    version: "2.0.0",
    releaseDate: "December 2026",
    license: "MIT License",
    copyrightYear: "2026",
    tagline:
      "An open-source analytics tool for analysts, built by an analyst — with privacy, simplicity, and universal compatibility at its core."
  },
  links: {
    githubRepo: "https://github.com/Kazehaya395/lytrize_desktop",
    githubReleases: "https://github.com/Kazehaya395/lytrize_desktop/releases",
    githubIssues: "https://github.com/Kazehaya395/lytrize_desktop/issues",
    linkedinProfile: "", // Placeholder: set to "https://www.linkedin.com/in/<your-handle>" when ready
    contactEmail: "vnat8638@gmail.com"
  },
  downloads: {
    // Set url to an official GitHub Release asset URL when published.
    // Leaving url empty shows a "Release link pending" badge and links to Releases.
    windows: {
      label: "Windows Installer (.exe)",
      filename: "Lytrize-Setup-2.0.0.exe",
      arch: "Windows 10 / 11 (x64)",
      size: "TBD",
      sha256: "Pending official release checksum",
      url: ""
    },
    linuxDeb: {
      label: "Linux Debian / Ubuntu (.deb)",
      filename: "lytrize_desktop_2.0.0_amd64.deb",
      arch: "amd64 (Ubuntu 22.04+, Debian 12+)",
      size: "TBD",
      sha256: "Pending official release checksum",
      url: ""
    },
    linuxRpm: {
      label: "Linux Fedora / RHEL / openSUSE (.rpm)",
      filename: "lytrize_desktop-2.0.0-1.x86_64.rpm",
      arch: "x86_64 (Fedora 39+, RHEL 9+)",
      size: "TBD",
      sha256: "Pending official release checksum",
      url: ""
    }
  },
  videos: [
    {
      id: "tour",
      title: "5-Minute Tour: From Raw CSV to Offline HTML Dashboard",
      duration: "Coming Soon",
      embedUrl: "" // Placeholder: add YouTube embed URL e.g. "https://www.youtube-nocookie.com/embed/VIDEO_ID"
    },
    {
      id: "cleaner",
      title: "Data Studio & 7-Tab Data Cleaner Deep Dive",
      duration: "Coming Soon",
      embedUrl: ""
    },
    {
      id: "metrics",
      title: "Star-Schema Modeling & Semantic Metrics (DAX-Style)",
      duration: "Coming Soon",
      embedUrl: ""
    }
  ]
};
