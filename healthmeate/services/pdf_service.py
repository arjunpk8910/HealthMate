from io import BytesIO
from xml.sax.saxutils import escape

from django.http import HttpResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def build_report_pdf(report, patient_name="Member", as_attachment=False):
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, title=str(report["name"]))
    styles = getSampleStyleSheet()

    elements = [
        Paragraph("HealthMate Medical Report", styles["Title"]),
        Spacer(1, 8),
        Paragraph(f"<b>Patient:</b> {escape(str(patient_name))}", styles["Normal"]),
        Paragraph(f"<b>Report:</b> {escape(str(report['name']))}", styles["Normal"]),
        Paragraph(f"<b>Date:</b> {escape(str(report['date']))}", styles["Normal"]),
        Paragraph(f"<b>Lab / Doctor:</b> {escape(str(report['provider']))}", styles["Normal"]),
        Paragraph(f"<b>Overall Status:</b> {escape(str(report['status']))}", styles["Normal"]),
        Spacer(1, 14),
        Paragraph("Summary", styles["Heading2"]),
        Paragraph(escape(str(report["summary"])), styles["Normal"]),
        Spacer(1, 14),
        Paragraph("Measured Parameters", styles["Heading2"]),
        Spacer(1, 6),
    ]

    table_data = [["Parameter", "Result", "Reference Range", "Status"]]
    for row in report.get("metrics", []):
        table_data.append([str(cell) for cell in row])

    table = Table(table_data, colWidths=[150, 100, 150, 90])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B4332")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                ("PADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)

    pdf_bytes = buffer.getvalue()
    buffer.close()

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    disposition = "attachment" if as_attachment else "inline"
    response["Content-Disposition"] = f'{disposition}; filename="{report["id"]}_report.pdf"'
    return response


def build_workouts_pdf(routines, total_minutes, goal_minutes=150, patient_name="Member"):
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, title="HealthMate Workout Plan")
    styles = getSampleStyleSheet()

    elements = [
        Paragraph("HealthMate Daily Fitness Routines", styles["Title"]),
        Spacer(1, 8),
        Paragraph(f"<b>Member:</b> {escape(str(patient_name))}", styles["Normal"]),
        Paragraph(
            f"<b>Weekly Progress:</b> {total_minutes} / {goal_minutes} active minutes",
            styles["Normal"],
        ),
        Spacer(1, 14),
    ]

    table_data = [["Routine", "Category", "Details", "Status"]]
    for item in routines:
        is_completed = item.completed if hasattr(item, "completed") else item["completed"]
        comp_at = item.completed_at if hasattr(item, "completed_at") else item["completed_at"]
        title = item.title if hasattr(item, "title") else item["title"]
        cat = item.category if hasattr(item, "category") else item["category"]
        meta = item.meta if hasattr(item, "meta") else item["meta"]
        status_text = f"Completed ({comp_at})" if is_completed else "Pending"
        table_data.append([str(title), str(cat), str(meta), str(status_text)])

    table = Table(table_data, colWidths=[130, 80, 180, 100])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B4332")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("PADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)

    pdf_bytes = buffer.getvalue()
    buffer.close()

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="healthmate_workout_plans.pdf"'
    return response
