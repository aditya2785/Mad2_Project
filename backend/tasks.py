
import csv
import io
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone

from html import escape
from celery import Celery
from celery.schedules import crontab
from sqlalchemy.orm import joinedload
from config import Config
from services import send_email

IST = timezone(timedelta(hours=5, minutes=30))
logger = logging.getLogger(__name__)

celery = Celery("exam_tasks", broker=Config.CELERY_BROKER_URL, backend=Config.CELERY_RESULT_BACKEND)
celery.conf.timezone = "Asia/Kolkata"
celery.conf.beat_schedule = {
    "daily-exam-reminders": {
        "task": "tasks.send_daily_exam_reminders",
        "schedule": crontab(hour=8, minute=0),
    },
    "monthly-admin-report": {
        "task": "tasks.send_monthly_admin_report",
        "schedule": crontab(day_of_month=1, hour=9, minute=0),
    },
}


# DAILY EXAM REMINDERS

@celery.task(name="tasks.send_daily_exam_reminders")
def send_daily_exam_reminders():
    from app import create_app
    from models import Booking, ExamSlot

    with create_app().app_context():
        today = datetime.now(IST).date()
        dates = {today.strftime("%Y-%m-%d"), (today + timedelta(days=1)).strftime("%Y-%m-%d")}

        bookings = Booking.query.options(
            joinedload(Booking.slot).joinedload(ExamSlot.exam),
            joinedload(Booking.slot).joinedload(ExamSlot.examiner),
            joinedload(Booking.student)
        ).filter_by(status="Booked").all()

        sent = failed = 0

        for b in bookings:
            slot = b.slot
            if slot.slot_date not in dates or slot.status in ("Cancelled", "Completed"):
                continue

            exam = slot.exam
            examiner = slot.examiner.full_name if slot.examiner else "Not assigned"

            body = f"""
            <h2>Examination Reminder</h2>
            <p>Hello {escape(b.student.full_name)},</p>
            <ul>
                <li>Examination: {escape(exam.exam_name)}</li>
                <li>Date: {slot.slot_date}</li>
                <li>Time: {slot.start_time} - {slot.end_time}</li>
                <li>Examiner: {escape(examiner)}</li>
                <li>Instructions: {escape(exam.instructions or "No additional instructions.")}</li>
            </ul>
            <p>Please be available on time.</p>
            """

            try:
                send_email(b.student.email, f"Reminder: {exam.exam_name}", body)
                sent += 1
            except Exception:
                logger.exception("Reminder email failed for booking %s", b.id)
                failed += 1

        return f"Sent {sent} reminders. Failed: {failed}"


# MONTHLY ADMIN REPORT

@celery.task(name="tasks.send_monthly_admin_report")
def send_monthly_admin_report():
    from app import create_app
    from models import User, Booking, Evaluation, ExamSlot

    with create_app().app_context():
        admin = User.query.filter_by(role="admin").first()
        if not admin:
            return "No admin found"

        now = datetime.now(IST)
        month_end = now.replace(day=1).date()
        month_start = (month_end - timedelta(days=1)).replace(day=1)
        month_name = month_start.strftime("%B %Y")

        bookings = Booking.query.options(
            joinedload(Booking.slot).joinedload(ExamSlot.exam),
        ).join(ExamSlot).filter(
            ExamSlot.slot_date >= month_start.strftime("%Y-%m-%d"),
            ExamSlot.slot_date < month_end.strftime("%Y-%m-%d")
        ).all()

        completed = [b for b in bookings if b.status == "Completed"]
        booking_ids = [b.id for b in bookings]

        evaluations = Evaluation.query.filter(
            Evaluation.booking_id.in_(booking_ids or [-1]),
            Evaluation.status == "Completed"
        ).all()

        evaluated_ids = {e.booking_id for e in evaluations}
        total_exams = len({b.slot.exam_id for b in completed})
        total_evaluated = len({e.student_id for e in evaluations})
        pending = sum(
            1 for b in bookings
            if b.status in ("Booked", "Completed")
            and b.slot.status != "Cancelled"
            and b.id not in evaluated_ids
            and b.slot.slot_date < now.strftime("%Y-%m-%d")
        )

        examiner_counts = Counter(e.examiner_id for e in evaluations if e.examiner_id)
        examiner_rows = ""

        for examiner_id, count in examiner_counts.most_common(5):
            examiner = User.query.filter_by(id=examiner_id).first()
            if examiner:
                examiner_rows += f"<tr><td>{escape(examiner.full_name)}</td><td>{count}</td></tr>"

        if not examiner_rows:
            examiner_rows = "<tr><td colspan='2'>No evaluations recorded</td></tr>"

        html = f"""
        <html><body style="font-family:Arial,sans-serif;">
        <h2>Monthly Examination Report - {month_name}</h2>
        <p>Hello {escape(admin.full_name)},</p>
        <table border="1" cellpadding="10" style="border-collapse:collapse;">
            <tr><th>Metric</th><th>Total</th></tr>
            <tr><td>Examinations Conducted</td><td>{total_exams}</td></tr>
            <tr><td>Students Evaluated</td><td>{total_evaluated}</td></tr>
            <tr><td>Completed Bookings</td><td>{len(completed)}</td></tr>
            <tr><td>Pending Evaluations</td><td>{pending}</td></tr>
        </table>
        <h3>Most Active Examiners</h3>
        <table border="1" cellpadding="10" style="border-collapse:collapse;">
            <tr><th>Examiner</th><th>Completed Evaluations</th></tr>
            {examiner_rows}
        </table>
        <p>Automatically generated by the Examination Management Portal.</p>
        </body></html>
        """

        try:
            send_email(admin.email, f"Monthly Examination Report - {month_name}", html)
        except Exception:
            logger.exception("Monthly admin report email failed")
            raise

        return f"Monthly report sent for {month_name}"


# STUDENT HISTORY CSV EXPORT

@celery.task(name="tasks.export_student_history_csv")
def export_student_history_csv(student_id):
    from app import create_app
    from models import Booking, Evaluation

    with create_app().app_context():
        bookings = Booking.query.filter_by(student_id=student_id).all()
        booking_ids = [b.id for b in bookings]

        evaluations = Evaluation.query.filter(
            Evaluation.booking_id.in_(booking_ids or [-1])
        ).all()
        evaluation_map = {e.booking_id: e for e in evaluations}

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Student ID", "Examination Name", "Course",
            "Examination Date", "Examiner", "Marks Obtained",
            "Booking Status"
        ])

        for b in bookings:
            exam = b.slot.exam
            ev = evaluation_map.get(b.id)
            marks = ev.total_marks if ev and exam.results_published else "N/A"

            writer.writerow([
                student_id,
                exam.exam_name,
                exam.course.course_name if exam.course else "",
                b.slot.slot_date,
                b.slot.examiner.full_name if b.slot.examiner else "",
                marks,
                b.status
            ])

        return output.getvalue()
