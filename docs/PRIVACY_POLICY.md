# Privacy Policy — Lytrize Analytics Desktop

**Effective Date:** December 12, 2026  
**Last Updated:** December 13, 2026  
**Application:** Lytrize Analytics Desktop ("Lytrize")  
**Repository:** [https://github.com/Kazehaya395/lytrize_desktop](https://github.com/Kazehaya395/lytrize_desktop)  
**Contact:** `vnat8638@gmail.com`

---

## 1. Local-First Privacy Architecture

Lytrize is an **offline-first, local desktop application** for data analysis and dashboard creation. Lytrize does **not** operate cloud servers, user-tracking analytics, advertising networks, or remote telemetry services.

All datasets you import, transformations you apply, charts and dashboards you build, and saved sessions remain **exclusively on your local computer**.

---

## 2. Information We Access (Optional Cloud & Network Features)

### Optional Cloud Storage Connectors
If you choose to connect an optional cloud storage account (**Google Drive / Google Sheets**, **Microsoft OneDrive**, or **Microsoft SharePoint**), Lytrize accesses only the minimum data needed to load and sync the datasets you select:

- **Google Drive & Google Sheets (`https://www.googleapis.com/auth/drive.file`):**
  - Access is strictly limited to the specific files and folders you explicitly choose for Lytrize through Google's file picker.
  - Lytrize reads file metadata (name, size, modified timestamp, checksum) to detect remote updates and downloads or exports selected datasets (`.csv`, `.tsv`, `.xlsx`, `.xls`, `.parquet`, `.pq`, or Google Sheets exported to `.xlsx`) directly to your local machine.
  - Lytrize reads your signed-in Google account email via `drive/v3/about` (or `oauth2/v2/userinfo` fallback) solely to display which account is connected in-app.
  - When using the legacy Google Drive Picker flow, your local system browser loads Google's official Picker script (`apis.google.com/js/api.js`).
  - Lytrize cannot browse, modify, or delete other files in your Google Drive that you have not explicitly granted.
- **Microsoft OneDrive & SharePoint (`User.Read`, `Files.Read`, and optionally `Sites.Read.All` for SharePoint):**
  - Used only to display your folders/document libraries inside Lytrize, check file change metadata (`eTag` / `lastModifiedDateTime`), and download selected datasets directly to your local machine.

### Optional Online Map Tiles
By default, **Map Plot** renders completely offline using bundled Natural Earth boundary data and MapLibre GL. Network requests to map tile providers occur **only** if you explicitly select an optional online satellite basemap inside Map Plot settings.

---

## 3. How OAuth Tokens & Cached Files Are Stored

- **Local Encrypted Storage Only:** OAuth access and refresh tokens are encrypted at rest using a per-installation 256-bit key (AES-256-GCM when available, with an authenticated SHA-256-CTR + HMAC-SHA256 fallback) and stored locally inside Lytrize's application data folder (for example, `~/.local/share/lytrize/cloud/tokens.enc` on Linux, or your user application-data folder on Windows) with owner-only file permissions (`0700`/`0600` on POSIX).
- **No Developer Server Transmission:** Your OAuth tokens and dataset contents are transmitted **only** directly between your computer and the official Google or Microsoft API endpoints. Lytrize's developer never receives, sees, or stores your tokens or files.
- **Excluded from Backups:** Encrypted OAuth tokens are excluded from `.lybackup` session export packages.

---

## 4. Google API Services User Data Policy (Limited Use Disclosure)

Lytrize's use and transfer of information received from Google APIs will adhere to the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including the **Limited Use** requirements:

- Lytrize uses Google Drive data solely to provide user-facing data analysis, visualization, and dataset synchronization features initiated by you inside the desktop application.
- Lytrize does **not** sell, rent, share, or transfer Google user data to third parties.
- Lytrize does **not** use Google user data for advertising, profiling, or training artificial intelligence / machine learning models.
- No human (including the developer) reads your Google user data; all processing occurs automatically and locally on your own device.

---

## 5. Data Retention & Deletion / Revoking Access

You are in full control of your data at all times:

- **Sign Out Inside Lytrize:** Click **Sign out** next to Google Drive or Microsoft OneDrive in **Vault & Sync** (or in the **Data Studio → Import** cloud dialog) to immediately delete your locally stored OAuth tokens.
- **Revoke Cloud Access Directly:**
  - **Google:** Visit [Google Account Third-Party Connections](https://myaccount.google.com/permissions) and remove **Lytrize**.
  - **Microsoft:** Visit [Microsoft Account Privacy / App Permissions](https://account.live.com/consent/Manage) and remove **Lytrize**.
- **Delete Local Data:** Delete Lytrize's local data directory (e.g., `~/.local/share/lytrize/`) to remove all locally cached cloud files, saved sessions, and tokens.

---

## 6. Children's Privacy

Lytrize is a general-purpose desktop analytics tool and is not directed to children under 13 (or the applicable age of digital consent in your jurisdiction). Lytrize does not knowingly collect personal information from children.

---

## 7. Changes to This Privacy Policy

We may update this Privacy Policy as Lytrize evolves. The "Last Updated" date at the top of this page reflects the most recent revision, and updates will be published in our GitHub repository and website.

---

## 8. Contact

If you have any questions about this Privacy Policy or Lytrize's handling of cloud permissions, please contact:

- **Email:** `vnat8638@gmail.com`
- **GitHub:** [https://github.com/Kazehaya395/lytrize_desktop](https://github.com/Kazehaya395/lytrize_desktop)
