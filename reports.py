"""Lab Reports & Analytics page with interactive biomarker trend chart and report viewer."""

import tkinter as tk
import customtkinter as ctk
from theme import COLORS, font, create_card, create_pill_badge, show_modal


class ReportsPage(ctk.CTkScrollableFrame):
    """Diagnostic lab reports list, filter, trend chart, and detailed biomarker view."""

    def __init__(self, master, state, navigate):
        super().__init__(master, fg_color=COLORS["bg"], corner_radius=0)
        self.state = state
        self.navigate = navigate
        self.selected_trend = "Hemoglobin"
        self.status_filter = "All"
        self.search_query = ""

        self.grid_columnconfigure(0, weight=1)
        self._build_ui()

    def refresh(self):
        for w in self.winfo_children():
            w.destroy()
        self._build_ui()

    def _build_ui(self):
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        # Banner
        banner = ctk.CTkFrame(container, fg_color="#DBEAFE", corner_radius=18, height=112)
        banner.pack(fill="x", pady=(0, 16))
        banner.pack_propagate(False)

        btxt = ctk.CTkFrame(banner, fg_color="transparent")
        btxt.place(x=28, y=20)
        ctk.CTkLabel(btxt, text="Lab Reports & Analytics", font=font(26, "bold"), text_color=COLORS["text"]).pack(anchor="w")
        ctk.CTkLabel(
            btxt,
            text="Review diagnostic test results, reference ranges, and longitudinal biomarker trends.",
            font=font(14),
            text_color="#1E293B",
        ).pack(anchor="w", pady=(4, 0))

        ctk.CTkButton(
            banner,
            text="+ Add Report",
            width=130,
            height=38,
            corner_radius=12,
            fg_color=COLORS["primary"],
            hover_color=COLORS["primary_hover"],
            font=font(13, "bold"),
            command=self._open_add_report_modal,
        ).place(relx=0.97, rely=0.5, anchor="e")

        # KPI Row
        kpis = ctk.CTkFrame(container, fg_color="transparent")
        kpis.pack(fill="x", pady=(0, 16))
        for i in range(4):
            kpis.grid_columnconfigure(i, weight=1, uniform="rkpi")

        total = len(self.state.reports)
        normal = sum(1 for r in self.state.reports if r["status"] == "Normal")
        borderline = total - normal
        latest_date = self.state.reports[0]["date"] if self.state.reports else "—"

        for idx, (lbl, val, fg) in enumerate([
            ("Total Reports", str(total), COLORS["primary"]),
            ("Normal Results", str(normal), COLORS["success_fg"]),
            ("Attention Needed", str(borderline), COLORS["warning_fg"]),
            ("Latest Checkup", latest_date, COLORS["text"]),
        ]):
            c = create_card(kpis, corner_radius=14)
            c.grid(row=0, column=idx, sticky="ew", padx=(0, 12 if idx < 3 else 0))
            inn = ctk.CTkFrame(c, fg_color="transparent")
            inn.pack(fill="x", padx=14, pady=12)
            ctk.CTkLabel(inn, text=lbl, font=font(12, "bold"), text_color=COLORS["text_muted"]).pack(anchor="w")
            ctk.CTkLabel(inn, text=val, font=font(21, "bold"), text_color=fg).pack(anchor="w", pady=(2, 0))

        # Biomarker Trend Chart Card
        chart_card = create_card(container, corner_radius=16)
        chart_card.pack(fill="x", pady=(0, 16))

        ch_hdr = ctk.CTkFrame(chart_card, fg_color="transparent")
        ch_hdr.pack(fill="x", padx=18, pady=(14, 6))
        ctk.CTkLabel(ch_hdr, text="📈  Biomarker Trend Analytics", font=font(16, "bold"), text_color=COLORS["text"]).pack(side="left")

        pills = ctk.CTkFrame(ch_hdr, fg_color="transparent")
        pills.pack(side="right")
        for key in self.state.report_trends:
            active = key == self.selected_trend
            ctk.CTkButton(
                pills,
                text=key,
                width=98,
                height=28,
                corner_radius=12,
                fg_color=COLORS["primary"] if active else COLORS["gray_pill_bg"],
                hover_color=COLORS["primary_hover"] if active else COLORS["border"],
                text_color="#FFFFFF" if active else COLORS["text"],
                font=font(11, "bold"),
                command=lambda k=key: self._select_trend(k),
            ).pack(side="left", padx=3)

        self.trend_canvas = tk.Canvas(chart_card, height=175, bg="#FFFFFF", highlightthickness=0)
        self.trend_canvas.pack(fill="x", padx=18, pady=(4, 14))
        self.trend_canvas.bind("<Configure>", lambda _e: self._draw_trend_chart())
        self.after(40, self._draw_trend_chart)

        # Filter + Search Bar for Reports List
        fbar = ctk.CTkFrame(container, fg_color="transparent")
        fbar.pack(fill="x", pady=(0, 10))

        for st in ["All", "Normal", "Borderline"]:
            active = self.status_filter == st
            ctk.CTkButton(
                fbar,
                text=st,
                width=92,
                height=32,
                corner_radius=14,
                fg_color=COLORS["navy"] if active else COLORS["surface"],
                hover_color=COLORS["navy_hover"] if active else COLORS["primary_soft"],
                text_color="#FFFFFF" if active else COLORS["text"],
                border_width=0 if active else 1,
                border_color=COLORS["border"],
                font=font(12, "bold"),
                command=lambda s=st: self._set_status(s),
            ).pack(side="left", padx=(0, 8))

        self.search_entry = ctk.CTkEntry(
            fbar,
            placeholder_text="Search report by test name, lab or doctor...",
            width=290,
            height=34,
            corner_radius=16,
            border_color=COLORS["border"],
            fg_color=COLORS["surface"],
            font=font(12),
        )
        self.search_entry.pack(side="right")
        if self.search_query:
            self.search_entry.insert(0, self.search_query)
        self.search_entry.bind("<Return>", lambda _e: self._apply_search())

        # Reports List
        q = self.search_query.strip().lower()
        shown = 0
        for rep in self.state.reports:
            if self.status_filter != "All" and rep["status"] != self.status_filter:
                continue
            if q and q not in f"{rep['title']} {rep['lab']} {rep['doctor']}".lower():
                continue
            shown += 1
            self._build_report_row(container, rep)

        if shown == 0:
            empty = create_card(container, corner_radius=14)
            empty.pack(fill="x", pady=6)
            ctk.CTkLabel(empty, text="No matching lab reports found.", font=font(14), text_color=COLORS["text_muted"]).pack(pady=28)

    def _select_trend(self, key: str):
        self.selected_trend = key
        self.refresh()

    def _set_status(self, st: str):
        self.status_filter = st
        self.refresh()

    def _apply_search(self):
        self.search_query = self.search_entry.get()
        self.refresh()

    def _draw_trend_chart(self):
        c = self.trend_canvas
        if not c.winfo_exists():
            return
        c.delete("all")
        w = max(c.winfo_width(), 520)
        h = max(c.winfo_height(), 170)

        pts = self.state.report_trends[self.selected_trend]
        vals = [p[1] for p in pts]
        pad_l, pad_r, pad_t, pad_b = 50, 36, 22, 28
        pw = max(w - pad_l - pad_r, 120)
        ph = max(h - pad_t - pad_b, 80)

        vmin = min(vals)
        vmax = max(vals)
        span = max(vmax - vmin, 4)
        y_lo = vmin - span * 0.35
        y_hi = vmax + span * 0.3

        for i in range(4):
            frac = i / 3
            y = pad_t + ph * (1 - frac)
            lbl_val = round(y_lo + (y_hi - y_lo) * frac, 1)
            c.create_line(pad_l, y, w - pad_r, y, fill="#E2E8F0", dash=(3, 3))
            c.create_text(pad_l - 8, y, text=str(lbl_val), anchor="e", fill="#64748B", font=("Segoe UI", 10))

        coords = []
        for i, (m, val) in enumerate(pts):
            x = pad_l + pw * i / max(len(pts) - 1, 1)
            y = pad_t + ph * (1 - (val - y_lo) / (y_hi - y_lo))
            coords.append((x, y, m, val))

        if len(coords) >= 2:
            bar_w = min(44, pw / (len(coords) * 2.2))
            for x, y, m, val in coords:
                c.create_rectangle(x - bar_w / 2, y, x + bar_w / 2, pad_t + ph, fill="#DBEAFE", outline="")
            line_pts = [coord for x, y, _, _ in coords for coord in (x, y)]
            c.create_line(line_pts, fill=COLORS["primary"], width=3, smooth=True)

        for x, y, m, val in coords:
            c.create_oval(x - 5, y - 5, x + 5, y + 5, fill=COLORS["primary"], outline="#FFFFFF", width=2)
            c.create_text(x, y - 13, text=str(val), fill=COLORS["text"], font=("Segoe UI", 9, "bold"))
            c.create_text(x, h - 11, text=m, fill="#475569", font=("Segoe UI", 10))

    def _build_report_row(self, parent, rep: dict):
        card = create_card(parent, corner_radius=14)
        card.pack(fill="x", pady=(0, 10))
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=12)

        icon_box = ctk.CTkFrame(row, fg_color=COLORS["primary_soft"], width=46, height=46, corner_radius=12)
        icon_box.pack(side="left", padx=(0, 14))
        icon_box.pack_propagate(False)
        ctk.CTkLabel(icon_box, text="🧪", font=font(20)).place(relx=0.5, rely=0.5, anchor="center")

        info = ctk.CTkFrame(row, fg_color="transparent")
        info.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(info, text=rep["title"], font=font(15, "bold"), text_color=COLORS["text"]).pack(anchor="w")
        ctk.CTkLabel(
            info,
            text=f"{rep['lab']}   •   Reviewed by {rep['doctor']}   •   📅 {rep['date']}",
            font=font(12),
            text_color=COLORS["text_muted"],
        ).pack(anchor="w", pady=(2, 0))

        is_norm = rep["status"] == "Normal"
        create_pill_badge(
            row,
            rep["status"],
            COLORS["success_bg"] if is_norm else COLORS["warning_bg"],
            COLORS["success_fg"] if is_norm else COLORS["warning_fg"],
        ).pack(side="left", padx=12)

        ctk.CTkButton(
            row,
            text="View Report →",
            width=118,
            height=34,
            corner_radius=10,
            fg_color=COLORS["primary_soft"],
            hover_color=COLORS["primary_border"],
            text_color=COLORS["primary"],
            font=font(12, "bold"),
            command=lambda r=rep: self._open_report_modal(r),
        ).pack(side="right")

    def _open_report_modal(self, rep: dict):
        win = show_modal(self, rep["title"], width=540, height=440)

        hdr = ctk.CTkFrame(win, fg_color=COLORS["surface_alt"], corner_radius=12)
        hdr.pack(fill="x", padx=20, pady=(16, 10))
        ctk.CTkLabel(hdr, text=rep["title"], font=font(18, "bold"), text_color=COLORS["text"]).pack(anchor="w", padx=14, pady=(10, 2))
        ctk.CTkLabel(hdr, text=f"{rep['lab']} • {rep['date']} • {rep['doctor']}", font=font(12), text_color=COLORS["text_muted"]).pack(anchor="w", padx=14, pady=(0, 10))

        ctk.CTkLabel(win, text=rep["summary"], font=font(13), text_color="#334155", wraplength=490, justify="left").pack(anchor="w", padx=22, pady=(4, 10))

        tbl = ctk.CTkScrollableFrame(win, fg_color=COLORS["surface_alt"], corner_radius=12)
        tbl.pack(fill="both", expand=True, padx=20, pady=(0, 14))

        for name, val, ref, st in rep["biomarkers"]:
            r = ctk.CTkFrame(tbl, fg_color="#FFFFFF", corner_radius=10)
            r.pack(fill="x", padx=8, pady=4)
            ctk.CTkLabel(r, text=name, font=font(13, "bold"), text_color=COLORS["text"], width=165, anchor="w").pack(side="left", padx=10, pady=8)
            ctk.CTkLabel(r, text=val, font=font(13, "bold"), text_color=COLORS["primary"], width=100, anchor="w").pack(side="left")
            ctk.CTkLabel(r, text=f"Ref: {ref}", font=font(11), text_color=COLORS["text_muted"], anchor="w").pack(side="left", fill="x", expand=True)
            ok = st == "Normal"
            create_pill_badge(
                r, st, COLORS["success_bg"] if ok else COLORS["warning_bg"], COLORS["success_fg"] if ok else COLORS["warning_fg"], font_size=11
            ).pack(side="right", padx=10)

    def _open_add_report_modal(self):
        win = show_modal(self, "Add Lab Report", width=420, height=340)
        ctk.CTkLabel(win, text="Log New Lab Report", font=font(18, "bold"), text_color=COLORS["text"]).pack(anchor="w", padx=22, pady=(18, 12))

        title_e = ctk.CTkEntry(win, placeholder_text="Test Title (e.g. Thyroid Panel TSH)", height=38, corner_radius=10)
        title_e.pack(fill="x", padx=22, pady=(0, 10))
        lab_e = ctk.CTkEntry(win, placeholder_text="Diagnostic Lab Name", height=38, corner_radius=10)
        lab_e.pack(fill="x", padx=22, pady=(0, 10))
        status_m = ctk.CTkOptionMenu(win, values=["Normal", "Borderline"], height=38, corner_radius=10)
        status_m.pack(fill="x", padx=22, pady=(0, 10))

        err = ctk.CTkLabel(win, text="", font=font(12), text_color=COLORS["danger_fg"])
        err.pack()

        def save():
            t = title_e.get().strip()
            l = lab_e.get().strip() or "Apollo Diagnostics, Kochi"
            if not t:
                err.configure(text="Please enter a test title.")
                return
            st = status_m.get()
            self.state.reports.insert(
                0,
                {
                    "id": f"rep_{len(self.state.reports)+1}",
                    "title": t,
                    "lab": l,
                    "date": "26 Nov 2025",
                    "doctor": "Dr. Smith",
                    "status": st,
                    "summary": "Newly added diagnostic report ready for doctor review.",
                    "biomarkers": [("Primary Marker", "Within Range" if st == "Normal" else "Review Needed", "Lab Standard", st)],
                },
            )
            self.state.add_notification("Reports", f"New Report Added: {t}", f"Uploaded from {l} ({st}).", target_page="reports")
            win.destroy()

        ctk.CTkButton(
            win, text="Save Report", height=40, corner_radius=10,
            fg_color=COLORS["primary"], hover_color=COLORS["primary_hover"], font=font(14, "bold"), command=save
        ).pack(fill="x", padx=22, pady=10)
