from __future__ import annotations

import sys
import os
import json
import traceback
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

# Ensure we can import modules from the src directory
SRC_DIR = os.path.abspath(os.path.dirname(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SRC_DIR, ".."))
sys.path.insert(0, SRC_DIR)

from models.entities import User, Book, Loan, Reservation
from models.enums import Role, BookCategory, LoanState
from patterns.observer import BookAvailabilitySubject
from patterns.penalty_strategy import LinearPenaltyStrategy, TieredPenaltyStrategy
from storage.in_memory import (
    InMemoryUserRepository,
    InMemoryBookRepository,
    InMemoryLoanRepository,
    InMemoryReservationRepository,
)
from services.loan_service import LoanService, SequentialIdGenerator
from services.reservation_service import ReservationService, ReservationQueueObserver
from services.auto_blocking import AutoBlockingService
from services.user_administration import UserAdministrationService
from utils.time_utils import ensure_aware_utc, calendar_overdue_days


class SimulatedClock:
    def __init__(self, start_time: datetime) -> None:
        self._t = ensure_aware_utc(start_time)

    def now(self) -> datetime:
        return self._t

    def advance_days(self, days: int) -> None:
        self._t += timedelta(days=days)


class CustomReservationQueueObserver(ReservationQueueObserver):
    def __init__(self, reservations: InMemoryReservationRepository, users: InMemoryUserRepository, books: InMemoryBookRepository) -> None:
        super().__init__(reservations)
        self._users = users
        self._books = books
        self.event_logs: list[dict[str, Any]] = []

    def on_book_available(self, book_id: str, available_copies: int) -> None:
        super().on_book_available(book_id, available_copies)
        
        # Add to custom logs
        q = self._res.queue_for_book(book_id)
        if q:
            head = q[0]
            reader = self._users.get_by_id(head.user_id)
            book = self._books.get_by_id(book_id)
            reader_name = reader.name if reader else head.user_id
            book_title = book.title if book else book_id
            log_entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event_type": "OBSERVER_NOTIFICATION",
                "message": f"🔔 Observer: Примірник книги '{book_title}' з'явився у наявності. Наступний читач у черзі '{reader_name}' сповіщений!",
                "details": {
                    "book_id": book_id,
                    "book_title": book_title,
                    "reader_id": head.user_id,
                    "reader_name": reader_name,
                    "available_copies": available_copies
                }
            }
            self.event_logs.append(log_entry)


# Global Application State
class LibraryApp:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.users_repo = InMemoryUserRepository()
        self.books_repo = InMemoryBookRepository()
        self.loans_repo = InMemoryLoanRepository()
        self.res_repo = InMemoryReservationRepository()
        
        # Starting point: 2026-06-05 12:00:00 UTC
        self.clock = SimulatedClock(datetime(2026, 6, 5, 12, 0, 0, tzinfo=timezone.utc))
        self.ids = SequentialIdGenerator()
        self.availability = BookAvailabilitySubject()
        
        # Default Penalty Strategy (Linear: 10 UAH/day)
        self.active_strategy_type = "linear"
        self.linear_rate = Decimal("10")
        self.tiered_low_rate = Decimal("5")
        self.tiered_high_rate = Decimal("15")
        self.tiered_threshold = 7
        
        self.penalty_strategy = LinearPenaltyStrategy(self.linear_rate)
        
        # Observers
        self.observer = CustomReservationQueueObserver(self.res_repo, self.users_repo, self.books_repo)
        self.availability.attach(self.observer)
        
        # Services
        self.loan_service = LoanService(
            users=self.users_repo,
            books=self.books_repo,
            loans=self.loans_repo,
            penalty=self.penalty_strategy,
            clock=self.clock,
            ids=self.ids,
            availability=self.availability,
            default_loan_days=14,
        )
        self.res_service = ReservationService(
            users=self.users_repo,
            books=self.books_repo,
            reservations=self.res_repo,
            ids=self.ids,
        )
        self.auto_blocking = AutoBlockingService(users=self.users_repo)
        self.admin_service = UserAdministrationService(users=self.users_repo)
        
        # Seed Data
        self._seed_data()
        
    def _seed_data(self) -> None:
        # Users
        self.users_repo.save(User(id="reader-1", name="Анна Читач", role=Role.READER, blocked_until=None, max_concurrent_loans=3))
        self.users_repo.save(User(id="reader-2", name="Богдан Книголюб", role=Role.READER, blocked_until=None, max_concurrent_loans=2))
        self.users_repo.save(User(id="reader-3", name="Віктор Забудько", role=Role.READER, blocked_until=None, max_concurrent_loans=3))
        self.users_repo.save(User(id="lib-1", name="Світлана Бібліотекар", role=Role.LIBRARIAN))
        
        # Books
        self.books_repo.save(Book(id="book-1", title="Python для початківців", category=BookCategory.STANDARD, total_copies=3, available_copies=3))
        self.books_repo.save(Book(id="book-2", title="Чистий код (Р. Мартін)", category=BookCategory.STANDARD, total_copies=2, available_copies=2))
        self.books_repo.save(Book(id="book-3", title="Паттерни проектування GoF", category=BookCategory.RARE, total_copies=1, available_copies=1))
        self.books_repo.save(Book(id="book-4", title="Велика Британська Енциклопедія", category=BookCategory.REFERENCE, total_copies=1, available_copies=1))

    def update_strategy(self, data: dict[str, Any]) -> None:
        st_type = data.get("strategy")
        if st_type == "linear":
            self.active_strategy_type = "linear"
            self.linear_rate = Decimal(str(data.get("rate", "10")))
            self.penalty_strategy = LinearPenaltyStrategy(self.linear_rate)
        elif st_type == "tiered":
            self.active_strategy_type = "tiered"
            self.tiered_low_rate = Decimal(str(data.get("low_rate", "5")))
            self.tiered_high_rate = Decimal(str(data.get("high_rate", "15")))
            self.tiered_threshold = int(data.get("threshold", 7))
            self.penalty_strategy = TieredPenaltyStrategy(
                low_rate=self.tiered_low_rate,
                high_rate=self.tiered_high_rate,
                threshold_days=self.tiered_threshold
            )
        # Update strategy in loan service
        self.loan_service._penalty = self.penalty_strategy


# Global instance
app_instance = LibraryApp()


def serialize_entity(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: serialize_entity(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [serialize_entity(x) for x in obj]
    elif hasattr(obj, "__dataclass_fields__"):
        res = {}
        for f in obj.__dataclass_fields__:
            val = getattr(obj, f)
            res[f] = serialize_entity(val)
        return res
    elif isinstance(obj, datetime):
        return obj.isoformat()
    elif isinstance(obj, Decimal):
        return float(obj)
    elif isinstance(obj, Enum):
        return obj.name
    return obj


class LibraryHTTPRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        # Prevent directory traversal attacks
        normalized_path = os.path.normpath(self.path)
        if normalized_path.startswith("..") or normalized_path.startswith("/../"):
            self.send_error(400, "Bad Request")
            return

        if self.path == "/" or self.path == "/index.html":
            static_html = os.path.join(SRC_DIR, "static", "index.html")
            self.serve_file(static_html, "text/html; charset=utf-8")
        elif self.path == "/api/status":
            self.send_json_response(self.get_status())
        elif self.path.startswith("/htmlcov/"):
            rel_path = self.path[1:]
            if rel_path.endswith("/") or os.path.isdir(os.path.join(PROJECT_ROOT, rel_path)):
                rel_path = os.path.join(rel_path, "index.html")
            file_path = os.path.join(PROJECT_ROOT, rel_path)
            content_type = self.get_content_type(file_path)
            self.serve_file(file_path, content_type)
        elif self.path.startswith("/reports/"):
            rel_path = self.path[1:]
            file_path = os.path.join(PROJECT_ROOT, rel_path)
            content_type = self.get_content_type(file_path)
            self.serve_file(file_path, content_type)
        else:
            self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length)
        
        try:
            data = json.loads(post_data.decode("utf-8")) if post_data else {}
        except Exception:
            self.send_json_error("Invalid JSON payload", 400)
            return

        try:
            if self.path == "/api/borrow":
                self.handle_borrow(data)
            elif self.path == "/api/return":
                self.handle_return(data)
            elif self.path == "/api/reserve":
                self.handle_reserve(data)
            elif self.path == "/api/cancel-reservation":
                self.handle_cancel_reservation(data)
            elif self.path == "/api/block":
                self.handle_block(data)
            elif self.path == "/api/unblock":
                self.handle_unblock(data)
            elif self.path == "/api/time-travel":
                self.handle_time_travel(data)
            elif self.path == "/api/change-strategy":
                self.handle_change_strategy(data)
            elif self.path == "/api/reset":
                app_instance.reset()
                self.send_json_response({"status": "success", "message": "Симуляцію скинуто"})
            else:
                self.send_error(404, "Not Found")
        except Exception as e:
            traceback.print_exc()
            self.send_json_error(str(e), 400)

    def serve_file(self, file_path: str, content_type: str) -> None:
        if os.path.exists(file_path) and os.path.isfile(file_path):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            with open(file_path, "rb") as f:
                self.wfile.write(f.read())
        else:
            self.send_error(404, f"File not found: {file_path}")

    def get_content_type(self, path: str) -> str:
        if path.endswith(".html"):
            return "text/html; charset=utf-8"
        elif path.endswith(".css"):
            return "text/css; charset=utf-8"
        elif path.endswith(".js"):
            return "application/javascript; charset=utf-8"
        elif path.endswith(".png"):
            return "image/png"
        elif path.endswith(".json"):
            return "application/json"
        elif path.endswith(".xml"):
            return "application/xml"
        return "application/octet-stream"

    def send_json_response(self, data: Any, status_code: int = 200) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode("utf-8"))

    def send_json_error(self, message: str, status_code: int = 400) -> None:
        self.send_json_response({"status": "error", "message": message}, status_code)

    def get_status(self) -> dict[str, Any]:
        users = app_instance.users_repo.list_all()
        books = app_instance.books_repo.list_all()
        
        # To list all loans, retrieve from the internal repo dictionary
        all_loans = list(app_instance.loans_repo._by_id.values())
        all_reservations = list(app_instance.res_repo._by_id.values())
        
        # Sort collections
        users.sort(key=lambda u: u.id)
        books.sort(key=lambda b: b.id)
        all_loans.sort(key=lambda l: l.id)
        all_reservations.sort(key=lambda r: r.sequence)

        # Calculate live penalties for active loans (for display in UI)
        now = app_instance.clock.now()
        loans_data = []
        for l in all_loans:
            loan_info = serialize_entity(l)
            if l.state == LoanState.ACTIVE:
                overdue = calendar_overdue_days(l.due_at, now)
                book = app_instance.books_repo.get_by_id(l.book_id)
                category = book.category if book else BookCategory.STANDARD
                live_penalty = app_instance.penalty_strategy.calculate(overdue, category)
                loan_info["live_penalty"] = float(live_penalty)
                loan_info["overdue_days"] = overdue
            else:
                loan_info["live_penalty"] = float(l.penalty_amount)
                loan_info["overdue_days"] = calendar_overdue_days(l.due_at, l.returned_at)
            
            # Add titles and user names for UI convenience
            book = app_instance.books_repo.get_by_id(l.book_id)
            user = app_instance.users_repo.get_by_id(l.user_id)
            loan_info["book_title"] = book.title if book else l.book_id
            loan_info["user_name"] = user.name if user else l.user_id
            loans_data.append(loan_info)

        res_data = []
        for r in all_reservations:
            res_info = serialize_entity(r)
            book = app_instance.books_repo.get_by_id(r.book_id)
            user = app_instance.users_repo.get_by_id(r.user_id)
            res_info["book_title"] = book.title if book else r.book_id
            res_info["user_name"] = user.name if user else r.user_id
            res_data.append(res_info)

        users_data = []
        for u in users:
            u_info = serialize_entity(u)
            u_info["is_currently_blocked"] = u.is_blocked_at(now)
            users_data.append(u_info)

        return {
            "status": "success",
            "current_time": app_instance.clock.now().isoformat(),
            "users": users_data,
            "books": serialize_entity(books),
            "loans": loans_data,
            "reservations": res_data,
            "event_logs": app_instance.observer.event_logs,
            "active_strategy": {
                "type": app_instance.active_strategy_type,
                "linear_rate": float(app_instance.linear_rate),
                "tiered_low_rate": float(app_instance.tiered_low_rate),
                "tiered_high_rate": float(app_instance.tiered_high_rate),
                "tiered_threshold": app_instance.tiered_threshold
            }
        }

    def handle_borrow(self, data: dict[str, Any]) -> None:
        user_id = data.get("user_id")
        book_id = data.get("book_id")
        loan_days = data.get("loan_days")
        
        if not user_id or not book_id:
            self.send_json_error("Поля user_id та book_id є обов'язковими")
            return
            
        if loan_days is not None:
            loan_days = int(loan_days)
            
        loan = app_instance.loan_service.borrow(user_id, book_id, loan_days)
        
        # Custom logging
        user = app_instance.users_repo.get_by_id(user_id)
        book = app_instance.books_repo.get_by_id(book_id)
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "BORROW_BOOK",
            "message": f"📖 Читач '{user.name}' взяв книгу '{book.title}' (Позика: {loan.id}) до {loan.due_at.date().isoformat()}"
        })
        
        self.send_json_response({
            "status": "success",
            "message": f"Книгу успішно видано!",
            "loan": serialize_entity(loan)
        })

    def handle_return(self, data: dict[str, Any]) -> None:
        loan_id = data.get("loan_id")
        if not loan_id:
            self.send_json_error("Поле loan_id є обов'язковим")
            return
            
        now = app_instance.clock.now()
        # Fetch loan details before returning to calculate overdue days for block policy
        loan = app_instance.loans_repo.get_by_id(loan_id)
        if not loan:
            self.send_json_error(f"Позику {loan_id} не знайдено")
            return
            
        user_id = loan.user_id
        book_id = loan.book_id
        
        # Call return
        returned_loan = app_instance.loan_service.return_loan(loan_id, now)
        
        # Apply Auto-blocking logic if necessary
        overdue_days = calendar_overdue_days(loan.due_at, now)
        suspension_user = app_instance.auto_blocking.maybe_suspend_reader(
            user_id, overdue_days, returned_loan.penalty_amount, now
        )
        
        # Custom logging
        user = app_instance.users_repo.get_by_id(user_id)
        book = app_instance.books_repo.get_by_id(book_id)
        msg = f"↩️ Читач '{user.name}' повернув книгу '{book.title}'."
        if overdue_days > 0:
            msg += f" Прострочення: {overdue_days} днів. Штраф: {returned_loan.penalty_amount} грн."
            if suspension_user and suspension_user.is_blocked_at(now):
                msg += f" ⚠️ Застосовано автоматичне блокування читача до {suspension_user.blocked_until.date().isoformat()}"
        else:
            msg += " Повернено вчасно."
            
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "RETURN_BOOK",
            "message": msg
        })

        self.send_json_response({
            "status": "success",
            "message": "Книгу успішно повернено!",
            "loan": serialize_entity(returned_loan),
            "suspended": suspension_user is not None and suspension_user.is_blocked_at(now),
            "blocked_until": suspension_user.blocked_until.isoformat() if (suspension_user and suspension_user.blocked_until) else None
        })

    def handle_reserve(self, data: dict[str, Any]) -> None:
        user_id = data.get("user_id")
        book_id = data.get("book_id")
        
        if not user_id or not book_id:
            self.send_json_error("Поля user_id та book_id є обов'язковими")
            return
            
        res = app_instance.res_service.enqueue(user_id, book_id)
        
        # Custom logging
        user = app_instance.users_repo.get_by_id(user_id)
        book = app_instance.books_repo.get_by_id(book_id)
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "RESERVE_BOOK",
            "message": f"⏳ Читач '{user.name}' став у чергу на книгу '{book.title}' (Резерв: {res.id}, Номер у черзі: {res.sequence})"
        })

        self.send_json_response({
            "status": "success",
            "message": "Успішно додано до черги резерву!",
            "reservation": serialize_entity(res)
        })

    def handle_cancel_reservation(self, data: dict[str, Any]) -> None:
        user_id = data.get("user_id")
        reservation_id = data.get("reservation_id")
        
        if not user_id or not reservation_id:
            self.send_json_error("Поля user_id та reservation_id є обов'язковими")
            return
            
        res = app_instance.res_repo.get_by_id(reservation_id)
        if not res:
            self.send_json_error(f"Резервування {reservation_id} не знайдено")
            return
            
        book_id = res.book_id
        app_instance.res_service.cancel(user_id, reservation_id)
        
        # Custom logging
        user = app_instance.users_repo.get_by_id(user_id)
        book = app_instance.books_repo.get_by_id(book_id)
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "CANCEL_RESERVATION",
            "message": f"❌ Читач '{user.name}' скасував свій резерв на книгу '{book.title}'"
        })

        self.send_json_response({
            "status": "success",
            "message": "Резервування успішно скасовано"
        })

    def handle_block(self, data: dict[str, Any]) -> None:
        librarian_id = data.get("librarian_id")
        reader_id = data.get("reader_id")
        until_str = data.get("until")
        
        if not librarian_id or not reader_id or not until_str:
            self.send_json_error("Поля librarian_id, reader_id та until є обов'язковими")
            return
            
        try:
            # simple iso parsing (assuming format like YYYY-MM-DD or full ISO)
            if "T" in until_str:
                until = datetime.fromisoformat(until_str.replace("Z", "+00:00"))
            else:
                until = datetime.strptime(until_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            self.send_json_error("Формат дати повинен бути YYYY-MM-DD або ISO-8601")
            return
            
        updated = app_instance.admin_service.block_reader_until(librarian_id, reader_id, until)
        
        # Custom logging
        lib = app_instance.users_repo.get_by_id(librarian_id)
        reader = app_instance.users_repo.get_by_id(reader_id)
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "MANUAL_BLOCK",
            "message": f"🚫 Бібліотекар '{lib.name}' заблокував читача '{reader.name}' до {updated.blocked_until.date().isoformat()}"
        })

        self.send_json_response({
            "status": "success",
            "message": "Читача успішно заблоковано",
            "user": serialize_entity(updated)
        })

    def handle_unblock(self, data: dict[str, Any]) -> None:
        librarian_id = data.get("librarian_id")
        reader_id = data.get("reader_id")
        
        if not librarian_id or not reader_id:
            self.send_json_error("Поля librarian_id та reader_id є обов'язковими")
            return
            
        updated = app_instance.admin_service.unblock_reader(librarian_id, reader_id)
        
        # Custom logging
        lib = app_instance.users_repo.get_by_id(librarian_id)
        reader = app_instance.users_repo.get_by_id(reader_id)
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "MANUAL_UNBLOCK",
            "message": f"🟢 Бібліотекар '{lib.name}' розблокував читача '{reader.name}'"
        })

        self.send_json_response({
            "status": "success",
            "message": "Читача успішно розблоковано",
            "user": serialize_entity(updated)
        })

    def handle_time_travel(self, data: dict[str, Any]) -> None:
        days = data.get("days")
        if days is None:
            self.send_json_error("Поле days є обов'язковим")
            return
            
        days = int(days)
        app_instance.clock.advance_days(days)
        
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "TIME_TRAVEL",
            "message": f"⏰ Час переведено вперед на {days} дн. Поточний час симуляції: {app_instance.clock.now().date().isoformat()}"
        })

        self.send_json_response({
            "status": "success",
            "message": f"Час переведено вперед на {days} днів",
            "current_time": app_instance.clock.now().isoformat()
        })

    def handle_change_strategy(self, data: dict[str, Any]) -> None:
        app_instance.update_strategy(data)
        
        strategy_desc = ""
        if app_instance.active_strategy_type == "linear":
            strategy_desc = f"Лінійна ({app_instance.linear_rate} грн/день)"
        else:
            strategy_desc = f"Ступенева ({app_instance.tiered_low_rate} грн/день до {app_instance.tiered_threshold} дн., далі {app_instance.tiered_high_rate} грн/день)"
            
        app_instance.observer.event_logs.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": "CHANGE_STRATEGY",
            "message": f"⚙️ Змінено стратегію нарахування штрафів на: {strategy_desc}"
        })

        self.send_json_response({
            "status": "success",
            "message": "Стратегію штрафів успішно оновлено"
        })


def run_server(port: int = 8000) -> None:
    server_address = ("", port)
    httpd = HTTPServer(server_address, LibraryHTTPRequestHandler)
    print(f"🚀 [Library Domain Simulator] Server running on http://localhost:{port}/")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
        httpd.server_close()


if __name__ == "__main__":
    port = 8000
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    run_server(port)
