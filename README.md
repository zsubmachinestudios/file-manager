<img width="1366" height="768" alt="file" src="https://github.com/user-attachments/assets/07c89335-89c1-4afc-b3f1-fd845d702aa1" />

# ADB Wireless File Manager 📂📡

Manage your Android smartphone files just like a desktop file manager—**wirelessly, at full local Wi-Fi speed, and 100% offline.**

No cloud uploads, no internet connection, no companion mobile apps, and no third-party Python dependencies required.

---

## ✨ Features

* **📂 Full Storage Browsing:** Navigate your phone's internal storage and folders effortlessly from your computer.
* **📤 Fast Wireless Uploads:** Push files and folders directly from your PC to your Android device over local Wi-Fi.
* **📥 Instant Downloads:** Pull photos, videos, APKs, and documents from your phone straight to your desktop.
* **📋 Organize with Ease:** Copy, move, delete, and create directories just like a native file explorer.
* **✏️ Quick Rename:** Rename files and folders directly on your device without touching your phone screen.
* **🔌 Wireless & USB ADB Support:** Connect over your local network via Wireless Debugging or plug in via USB.
* **🔒 100% Offline-First & Zero-Dependency:** Built purely with Python's standard library. No `pip install` packages, no cloud servers, and no external tracking.

---

## 📋 Prerequisites

1. **Python 3.8+** installed on your computer (Windows, Linux, or macOS).
2. **Android Device Setup:**
   * Open **Settings** → **About phone** → tap **Build number** 7 times to enable **Developer options**.
   * Go to **Developer options** and turn on **USB debugging** (and **Wireless debugging** for cable-free transfers).
3. **Android SDK Platform Tools (`adb`):**
   * Works with your existing `adb` installation (download from https://dl.google.com/android/repository/platform-tools-latest-windows.zip ).

---

## 🚀 Quick Start & Installation

Because this project uses **only Python's built-in standard library**, you do not need to run `pip install` for any third-party packages.

### 1. Download the script from realese page

### 2. Run the File Manager
```bash
python phone.py
```
---


## 💡 Why Local ADB File Transfer?

| Feature | Cloud Storage | MTP (Standard USB) | ADB Wireless File Manager |
| :--- | :---: | :---: | :---: |
| **Works Offline** | ❌ | ✅ | ✅ |
| **No Cables Needed** | ✅ | ❌ | ✅ |
| **No File Size / Storage Caps** | ❌ | ✅ | ✅ |
| **Zero Mobile App Required** | ❌ | ✅ | ✅ |
| **100% Private (Local LAN)** | ❌ | ✅ | ✅ |

---

## 🤝 Contributing

This project is open source and built for the community. Bug reports, feature ideas, and pull requests are welcome!

