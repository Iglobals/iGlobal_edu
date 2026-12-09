from flask import render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from functools import wraps
from app import app, db
from models import User, Book, Review, Purchase, ApprovedAgent, BookSwitchAudit
import mongo_books
from datetime import datetime
import re
import io
import os
from html import unescape


def _has_book_content(value):
    """Treat Quill's empty <p><br></p> as empty, but allow image/table content."""
    value = value or ''
    text = unescape(re.sub(r'<[^>]*>', '', value))
    if re.sub(r'[\s\u00a0\u200b]+', '', text):
        return True
    return bool(re.search(r'<(?:img|table|iframe|video|audio|hr)\b', value, re.IGNORECASE))


def _chapter_form_data(titles, contents):
    chapters, content = [], []
    row_count = max(len(titles), len(contents))
    for i in range(row_count):
        title = (titles[i] if i < len(titles) else '').strip()
        body = (contents[i] if i < len(contents) else '').strip()
        if not title and not _has_book_content(body):
            continue
        if not _has_book_content(body):
            raise ValueError(f'Chapter {title or i + 1} has no content. Add its content or remove the empty chapter.')
        chapters.append(title or f'Chapter {len(chapters) + 1}')
        content.append(body)
    if not content:
        raise ValueError('Add content to at least one chapter before saving this book.')
    return chapters, content


def _persist_book_content(book_id, content, previous_pages=None):
    """Coordinate Mongo page writes with the SQL metadata commit, compensating
    Mongo if either side fails so the book cannot silently publish empty pages."""
    try:
        mongo_books.replace_all_chapters(book_id, content)
        db.session.commit()
    except Exception:
        db.session.rollback()
        try:
            if previous_pages is None:
                mongo_books.delete_book(book_id)
            else:
                mongo_books.replace_book_pages(book_id, previous_pages)
        except Exception:
            app.logger.exception('Failed to restore Mongo book content after save failure; book_id=%s', book_id)
        raise

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            flash('You need admin privileges to access this page.', 'danger')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated_function

@app.route('/admin')
@login_required
@admin_required
def admin_dashboard():
    total_books = Book.query.count()
    total_users = User.query.filter_by(is_admin=False).count()
    total_purchases = Purchase.query.filter_by(payment_status='success').count()
    total_reviews = Review.query.count()
    
    recent_purchases = Purchase.query.filter_by(payment_status='success').order_by(Purchase.created_at.desc()).limit(10).all()
    recent_reviews = Review.query.order_by(Review.created_at.desc()).limit(10).all()
    
    # Calculate revenue
    total_revenue = db.session.query(db.func.sum(Purchase.amount_paid)).filter_by(payment_status='success').scalar() or 0
    
    return render_template('admin/dashboard.html',
                         total_books=total_books,
                         total_users=total_users,
                         total_purchases=total_purchases,
                         total_reviews=total_reviews,
                         total_revenue=total_revenue,
                         recent_purchases=recent_purchases,
                         recent_reviews=recent_reviews)

@app.route('/admin/books')
@login_required
@admin_required
def admin_books():
    # Lean query — no content/chapters JSON, just metadata + aggregated counts
    from sqlalchemy import func
    rows = db.session.query(
        Book.id, Book.title, Book.author, Book.category,
        Book.image_url, Book.price_naira, Book.is_free, Book.created_at,
        func.json_array_length(Book.chapters).label('chapter_count'),
        func.count(Purchase.id).filter(Purchase.payment_status == 'success').label('sales_count')
    ).outerjoin(Purchase, Purchase.book_id == Book.id)\
     .group_by(Book.id)\
     .order_by(Book.created_at.desc()).all()
    return render_template('admin/books.html', books=rows)

@app.route('/admin/books/create', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_create_book():
    if request.method == 'POST':
        title = request.form.get('title')
        author = request.form.get('author')
        category = request.form.get('category')
        description = request.form.get('description')
        image_url = request.form.get('image_url')
        price_naira = float(request.form.get('price_naira', 0))
        is_free = request.form.get('is_free') == 'on'
        
        # Process content
        content_type = request.form.get('content_type')
        
        if content_type in ('chapters', 'docx'):
            # Both editor modes submit aligned chapter title/content arrays.
            chapter_titles = request.form.getlist('chapter_titles[]')
            chapter_contents = request.form.getlist('chapter_contents[]')
            try:
                chapters, content = _chapter_form_data(chapter_titles, chapter_contents)
            except ValueError as exc:
                flash(str(exc), 'danger')
                return redirect(url_for('admin_create_book'))
        else:
            # Whole content - try to split by chapters automatically
            whole_content = request.form.get('whole_content', '')
            if not _has_book_content(whole_content):
                flash('Add book content before saving. The book was not created.', 'danger')
                return redirect(url_for('admin_create_book'))
            chapters, content = process_whole_content(whole_content)
            if not content or not any(_has_book_content(part) for part in content):
                flash('Add book content before saving. The book was not created.', 'danger')
                return redirect(url_for('admin_create_book'))

        if not content or not any(_has_book_content(part) for part in content):
            flash('Add book content before saving. The book was not created.', 'danger')
            return redirect(url_for('admin_create_book'))

        book = Book(
            title=title,
            author=author,
            category=category,
            description=description,
            image_url=image_url,
            price_naira=price_naira,
            is_free=is_free,
            chapters=chapters,
        )

        db.session.add(book)
        try:
            db.session.flush()  # reserve the id before writing its Mongo pages
            _persist_book_content(book.id, content)
        except Exception:
            app.logger.exception('Admin book creation failed while saving content')
            flash('The book could not be saved completely. Please try again; no partial book was published.', 'danger')
            return redirect(url_for('admin_create_book'))

        flash(f'Book "{title}" created successfully!', 'success')
        return redirect(url_for('admin_books'))
    
    return render_template('admin/create_book.html')

@app.route('/admin/books/<int:book_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_edit_book(book_id):
    book = Book.query.get_or_404(book_id)
    
    if request.method == 'POST':
        book.title = request.form.get('title')
        book.author = request.form.get('author')
        book.category = request.form.get('category')
        book.description = request.form.get('description')
        book.image_url = request.form.get('image_url')
        book.price_naira = float(request.form.get('price_naira', 0))
        book.is_free = request.form.get('is_free') == 'on'
        
        # Update chapters and content
        chapter_titles = request.form.getlist('chapter_titles[]')
        chapter_contents = request.form.getlist('chapter_contents[]')
        try:
            chapters, content = _chapter_form_data(chapter_titles, chapter_contents)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('admin_edit_book', book_id=book.id))

        previous_pages = mongo_books.get_book_pages(book.id)
        book.chapters = chapters
        try:
            _persist_book_content(book.id, content, previous_pages=previous_pages)
        except Exception:
            app.logger.exception('Admin book edit failed while saving content; book_id=%s', book.id)
            flash('The book could not be saved completely. Please try again; the previous content was restored.', 'danger')
            return redirect(url_for('admin_edit_book', book_id=book.id))

        flash(f'Book "{book.title}" updated successfully!', 'success')
        return redirect(url_for('admin_books'))

    # One HTML string per chapter (pages concatenated) - matches what the
    # editor UI works with today. See mongo_books.py for why real per-page
    # data now exists in storage even though this editor doesn't expose
    # individual pages as separate editable units yet.
    chapter_html_list = [mongo_books.get_chapter_html(book.id, i) or '' for i in range(len(book.chapters or []))]
    return render_template('admin/edit_book.html', book=book, chapter_html_list=chapter_html_list)

@app.route('/admin/books/<int:book_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_book(book_id):
    book = Book.query.get_or_404(book_id)
    title = book.title

    db.session.delete(book)
    db.session.commit()
    mongo_books.delete_book(book_id)

    flash(f'Book "{title}" deleted successfully!', 'success')
    return redirect(url_for('admin_books'))

@app.route('/admin/books/<int:book_id>/view')
@login_required
@admin_required
def admin_book_view(book_id):
    # Only metadata — content fetched on demand via /api/admin/book/<id>/chapter/<n>
    book = db.session.query(
        Book.id, Book.title, Book.author, Book.chapters
    ).filter(Book.id == book_id).first_or_404()
    return render_template('admin/bookview.html', book=book)


@app.route('/api/admin/book/<int:book_id>/chapter/<int:chapter_index>')
@login_required
@admin_required
def admin_get_chapter(book_id, chapter_index):
    """Admin-only chapter fetch — no purchase check needed."""
    book = db.session.query(
        Book.id, Book.chapters
    ).filter(Book.id == book_id).first_or_404()

    total = len(book.chapters or [])
    if chapter_index < 0 or chapter_index >= total:
        return jsonify({'error': 'Chapter not found'}), 404

    html = mongo_books.get_chapter_html(book_id, chapter_index)
    if html is None:
        return jsonify({'error': 'Chapter not found'}), 404

    resp = jsonify({'html': html, 'total': total})
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    return resp


@app.route('/admin/books/<int:book_id>/purchases')
@login_required
@admin_required
def admin_book_purchases(book_id):
    book = Book.query.get_or_404(book_id)
    purchases = Purchase.query.filter_by(book_id=book_id, payment_status='success').order_by(Purchase.created_at.desc()).all()
    
    total_revenue = sum(p.amount_paid for p in purchases)
    
    return render_template('admin/book_purchases.html', book=book, purchases=purchases, total_revenue=total_revenue)

@app.route('/admin/reviews')
@login_required
@admin_required
def admin_reviews():
    reviews = Review.query.order_by(Review.created_at.desc()).all()
    return render_template('admin/reviews.html', reviews=reviews)

@app.route('/admin/reviews/<int:review_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_review(review_id):
    review = Review.query.get_or_404(review_id)
    
    db.session.delete(review)
    db.session.commit()
    
    flash('Review deleted successfully!', 'success')
    return redirect(url_for('admin_reviews'))

@app.route('/admin/users')
@login_required
@admin_required
def admin_users():
    q = request.args.get('q', '').strip()
    query = User.query.filter_by(is_admin=False)
    if q:
        query = query.filter(db.or_(User.email.ilike(f'%{q}%'), User.full_name.ilike(f'%{q}%')))
    users = query.order_by(User.created_at.desc()).all()
    return render_template('admin/users.html', users=users, q=q)

@app.route('/admin/users/<int:user_id>')
@login_required
@admin_required
def admin_user_detail(user_id):
    user = User.query.get_or_404(user_id)
    purchases = Purchase.query.filter_by(user_id=user_id, payment_status='success').all()
    switch_history = {}
    for purchase in purchases:
        switch_history[purchase.id] = BookSwitchAudit.query.filter_by(
            purchase_id=purchase.id).order_by(BookSwitchAudit.switched_at.asc()).all()
    pending_purchases = Purchase.query.filter_by(user_id=user_id).filter(
        Purchase.payment_status != 'success'
    ).order_by(Purchase.created_at.desc()).all()
    reviews = Review.query.filter_by(user_id=user_id).all()

    total_spent = sum(p.amount_paid for p in purchases)

    # Paid books this user does NOT already own - candidates for a "switch".
    owned_ids = {p.book_id for p in purchases}
    switch_options = [b for b in Book.query.filter_by(is_free=False).order_by(Book.title).all()
                      if b.id not in owned_ids]

    return render_template('admin/user_detail.html', user=user, purchases=purchases,
                           pending_purchases=pending_purchases, reviews=reviews,
                           switch_history=switch_history,
                           total_spent=total_spent, switch_options=switch_options)


@app.route('/admin/purchases/<int:purchase_id>/verify', methods=['POST'])
@login_required
@admin_required
def admin_verify_pending_purchase(purchase_id):
    """Verify a pending purchase directly with Paystack, then use the same
    idempotent fulfillment path as callbacks and webhooks."""
    import requests
    import payments

    purchase = Purchase.query.get_or_404(purchase_id)
    back = redirect(url_for('admin_user_detail', user_id=purchase.user_id))
    if purchase.payment_status == 'success':
        flash('This purchase is already successful.', 'info')
        return back
    if not purchase.payment_reference:
        flash('This pending purchase has no Paystack reference and cannot be verified.', 'danger')
        return back

    secret = app.config.get('PAYSTACK_SECRET_KEY', '')
    if not secret:
        flash('Paystack verification is not configured on this application.', 'danger')
        return back
    try:
        response = requests.get(
            f'https://api.paystack.co/transaction/verify/{purchase.payment_reference}',
            headers={'Authorization': f'Bearer {secret}'}, timeout=12)
        payload = response.json()
        tx = payload.get('data') or {}
        if response.status_code != 200 or not payload.get('status'):
            app.logger.warning('Admin verification found no Paystack transaction for purchase_id=%s', purchase.id)
            flash('Paystack could not verify this transaction. No purchase changes were made.', 'warning')
            return back
        customer_email = ((tx.get('customer') or {}).get('email') or '').strip().lower()
        user = db.session.get(User, purchase.user_id)
        metadata = tx.get('metadata') or {}
        metadata_user_id = metadata.get('user_id')
        metadata_book_id = metadata.get('book_id')
        if (customer_email != (user.email or '').strip().lower()
                or (metadata_user_id is not None and str(metadata_user_id) != str(user.id))
                or (metadata_book_id is not None and str(metadata_book_id) != str(purchase.book_id))):
            app.logger.critical('Paystack transaction identity mismatch for purchase_id=%s', purchase.id)
            flash('Paystack transaction details do not match this customer and book. No changes were made.', 'danger')
            return back
        result = payments.fulfil_charge(tx)
        if result.ok:
            flash('Paystack verified the payment and book access has been reconciled.', 'success')
        elif result.status == payments.AMOUNT_TOO_LOW:
            flash('Paystack confirms a payment, but its amount is below the expected purchase amount. No access was granted.', 'danger')
        else:
            flash(f'Payment was not fulfilled ({result.status}). No access was granted.', 'danger')
    except Exception:
        db.session.rollback()
        app.logger.exception('Admin Paystack verification failed for purchase_id=%s', purchase.id)
        flash('Could not complete Paystack verification. Please retry later.', 'danger')
    return back


def _regrant_exam_access(record, kind, user, book):
    """Grant iTest exam access for `book` after an admin book switch. Uses a
    fresh event_id because iTest dedupes on it - re-sending the original
    payment's event_id would be silently ignored. Never raises; returns a
    short status string for the admin flash message."""
    import itest_client
    record.exam_access_granted_at = None
    record.exam_access_last_error = None
    if not book.exam_keys:
        return 'new book has no exam keys'
    if not itest_client.is_configured():
        record.exam_access_last_error = 'iTest not configured (ITEST_BASE_URL / ITEST_WEBHOOK_SECRET)'
        return 'iTest not configured - grant left pending'
    try:
        itest_client.grant_exam_access(
            event_id=f'switch:{kind}:{record.id}:{book.id}:{int(datetime.utcnow().timestamp())}',
            email=user.email,
            full_name=user.full_name,
            exam_keys=book.exam_keys or [],
            reference=record.payment_reference,
            book_id=book.id,
            book_title=book.title,
        )
    except Exception as exc:
        record.exam_access_last_error = f'{datetime.utcnow().isoformat()}Z {exc}'[:2000]
        return f'iTest grant failed ({exc})'
    record.exam_access_granted_at = datetime.utcnow()
    return 'exam access granted on iTest'


@app.route('/admin/purchases/<int:purchase_id>/switch', methods=['POST'])
@login_required
@admin_required
def admin_switch_purchase(purchase_id):
    """Move a successful purchase to a different book - for students who
    bought the wrong title. Keeps the original payment record/reference;
    only the book it unlocks changes."""
    from models import LibraryItem, ReferralCommission, ExamAccessPurchase
    import exam_packages

    purchase = Purchase.query.get_or_404(purchase_id)
    back = redirect(url_for('admin_user_detail', user_id=purchase.user_id))

    if purchase.payment_status != 'success':
        flash('Only successful purchases can be switched.', 'danger')
        return back

    new_book_id = request.form.get('new_book_id', type=int)
    new_book = db.session.get(Book, new_book_id) if new_book_id else None
    if new_book is None:
        flash('Please choose a book to switch to.', 'danger')
        return back

    old_book = db.session.get(Book, purchase.book_id)
    if new_book.id == old_book.id:
        flash('That is already the book on this purchase.', 'warning')
        return back

    user = db.session.get(User, purchase.user_id)

    # The user may not already own the target book (unique user+book).
    conflict = Purchase.query.filter_by(user_id=user.id, book_id=new_book.id).first()
    if conflict and conflict.payment_status == 'success':
        flash(f'{user.email} already owns "{new_book.title}".', 'danger')
        return back

    try:
        # A leftover pending/failed attempt on the target book would block
        # the unique constraint - it was never paid, so it's safe to drop.
        if conflict:
            db.session.delete(conflict)
            db.session.flush()

        db.session.add(BookSwitchAudit(
            purchase_id=purchase.id,
            admin_user_id=current_user.id,
            old_book_id=old_book.id,
            new_book_id=new_book.id,
        ))
        purchase.book_id = new_book.id

        # Library: swap the old book's entry for the new one.
        LibraryItem.query.filter_by(user_id=user.id, book_id=old_book.id).delete()
        if not LibraryItem.query.filter_by(user_id=user.id, book_id=new_book.id).first():
            db.session.add(LibraryItem(user_id=user.id, book_id=new_book.id))

        # Referral commissions follow the purchase.
        ReferralCommission.query.filter_by(purchase_id=purchase.id).update({'book_id': new_book.id})

        notes = []
        if purchase.package == 'book_exam':
            if exam_packages.offers_exam_package(new_book):
                notes.append(_regrant_exam_access(purchase, 'purchase', user, new_book))
            else:
                notes.append('new book has no exam package, so exam access was NOT transferred')

        # A separately-bought exam upgrade for the old book moves too.
        upgrade = ExamAccessPurchase.query.filter_by(user_id=user.id, book_id=old_book.id,
                                                     payment_status='success').first()
        if upgrade:
            stale = ExamAccessPurchase.query.filter_by(user_id=user.id, book_id=new_book.id).first()
            if stale and stale.payment_status != 'success':
                db.session.delete(stale)
                db.session.flush()
                stale = None
            if stale is None and exam_packages.offers_exam_package(new_book):
                upgrade.book_id = new_book.id
                notes.append('exam upgrade: ' + _regrant_exam_access(upgrade, 'upgrade', user, new_book))
            else:
                notes.append('exam upgrade could not be moved to the new book')

        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.exception('Admin purchase switch failed')
        flash(f'Switch failed: {exc}', 'danger')
        return back

    app.logger.info('Admin %s switched purchase %s (%s) from book %s to %s',
                    current_user.email, purchase.id, user.email, old_book.id, new_book.id)

    msg = f'Switched {user.email} from "{old_book.title}" to "{new_book.title}".'
    if (new_book.price_naira or 0) != (old_book.price_naira or 0):
        msg += (f' Note: price differs (paid ₦{purchase.amount_paid:,.0f}, '
                f'new book is ₦{new_book.price_naira or 0:,.0f}).')
    if notes:
        msg += ' ' + '; '.join(notes).capitalize() + '.'
    msg += ' Remember to let the student know.'
    flash(msg, 'success')
    return back


@app.route('/admin/agents/approved', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_approved_agents():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not email:
            flash('Email cannot be empty.', 'danger')
        elif ApprovedAgent.query.filter_by(email=email).first():
            flash('This email is already approved.', 'warning')
        else:
            new_agent = ApprovedAgent(email=email)
            db.session.add(new_agent)
            db.session.commit()
            flash(f'Email {email} added to approved agents.', 'success')
        return redirect(url_for('admin_approved_agents'))

    agents = ApprovedAgent.query.order_by(ApprovedAgent.created_at.desc()).all()
    return render_template('admin/approved_agents.html', agents=agents)


@app.route('/admin/agents/approved/<int:agent_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_approved_agent(agent_id):
    agent = ApprovedAgent.query.get_or_404(agent_id)
    email = agent.email
    db.session.delete(agent)
    db.session.commit()
    flash(f'Approved agent {email} removed.', 'success')
    return redirect(url_for('admin_approved_agents'))


def process_whole_content(content):
    """
    Process whole content and try to split into chapters automatically.
    Looks for patterns like:
    - Chapter 1: Title
    - Chapter 1 - Title
    - CHAPTER 1: TITLE
    - 1. Title
    """
    # Try to find chapter markers
    chapter_pattern = r'(?:Chapter|CHAPTER|Ch\.?)\s*(\d+)[\s:.-]+([^\n]+)'
    matches = list(re.finditer(chapter_pattern, content, re.IGNORECASE))
    
    if matches:
        chapters = []
        contents = []
        
        for i, match in enumerate(matches):
            chapter_num = match.group(1)
            chapter_title = match.group(2).strip()
            chapters.append(f"Chapter {chapter_num}: {chapter_title}")
            
            # Get content from this chapter to the next (or end)
            start = match.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
            chapter_content = content[start:end].strip()
            
            # Wrap in basic HTML if not already
            if not chapter_content.startswith('<'):
                chapter_content = f'<h2 class="text-2xl font-bold text-[#6B2D5C] mb-6 font-condensed">{chapters[-1]}</h2><p class="mb-4">{chapter_content}</p>'
            
            contents.append(chapter_content)
        
        return chapters, contents
    else:
        # No chapters found, treat as single chapter
        chapters = ['Full Content']
        if not content.startswith('<'):
            content = f'<div class="mb-4">{content}</div>'
        contents = [content]
        return chapters, contents

@app.route('/admin/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_settings():
    if request.method == 'POST':
        # Handle settings update
        flash('Settings updated successfully!', 'success')
        return redirect(url_for('admin_settings'))

    return render_template('admin/settings.html')


@app.route('/admin/upload-image', methods=['POST'])
@login_required
@admin_required
def admin_upload_image():
    """Upload an image file from the Quill editor to Cloudinary and return the URL."""
    import cloudinary.uploader

    f = request.files.get('image')
    if not f:
        return jsonify({'error': 'No file received'}), 400

    allowed = {'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/svg+xml'}
    if f.mimetype not in allowed:
        return jsonify({'error': 'Unsupported file type'}), 400

    try:
        result = cloudinary.uploader.upload(
            f.stream,
            folder='iglobals/books',
            resource_type='image'
        )
        return jsonify({'url': result['secure_url']})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _fix_interrupted_lists(soup):
    """
    Mammoth splits interrupted numbered lists into multiple <ol> blocks,
    each restarting at 1. This function finds ALL <ol> elements anywhere
    in the document (not just top-level) and sets the correct `start`
    attribute so numbering is continuous across interruptions.
    """
    from bs4 import NavigableString, Tag

    def fix_in_parent(parent):
        children = [c for c in parent.children if isinstance(c, Tag)]
        running = 0
        last_ol = None

        for child in children:
            if child.name == 'ol':
                if running > 0:
                    # This ol continues a previous one — set start
                    child['start'] = running + 1
                running += len(child.find_all('li', recursive=False))
                last_ol = child
            elif child.name in ('h1','h2','h3','h4','p','blockquote','div'):
                # Interrupting content — keep running count alive
                # Recurse into divs in case lists are nested inside them
                if child.name == 'div':
                    fix_in_parent(child)
            else:
                # Something else resets the list context
                running = 0
                last_ol = None

    fix_in_parent(soup)


class DocxProcessingError(Exception):
    """Carries a user-facing error message, same wording as before this was
    extracted into a shared function - see process_docx_bytes()."""
    pass


def process_docx_bytes(file_bytes: bytes) -> dict:
    """
    Converts raw .docx bytes to HTML with mammoth, splits on <h1> tags (each
    H1 = chapter title) and on manual page breaks within each chapter (see
    docx_pages.py). Shared by both the direct file-upload route
    (admin_parse_docx) and the Google Docs import route (admin_import_google_doc)
    below - a Google Doc exported as .docx is just another .docx file by the
    time it gets here, same pipeline either way.

    Returns {chapters, pages, warnings}. Raises DocxProcessingError with a
    user-facing message on any failure.
    """
    try:
        import mammoth
        from bs4 import BeautifulSoup
    except ImportError:
        raise DocxProcessingError('Server is missing required libraries (mammoth / beautifulsoup4). Ask your developer to run: pip install mammoth beautifulsoup4')

    style_map = """
        p[style-name='Heading 1'] => h1:fresh
        p[style-name='Heading 2'] => h2:fresh
        p[style-name='Heading 3'] => h3:fresh
        p[style-name='Heading 4'] => h4:fresh
        r[style-name='Strong']    => strong
        r[style-name='Emphasis']  => em
    """

    import base64

    def convert_image(image):
        try:
            import cloudinary.uploader
            with image.open() as img_bytes:
                data = img_bytes.read()
            result = cloudinary.uploader.upload(
                data,
                folder='iglobals/books',
                resource_type='image'
            )
            return {'src': result['secure_url']}
        except Exception:
            # Fallback to base64 if Cloudinary is not configured
            try:
                with image.open() as img_bytes:
                    encoded = base64.b64encode(img_bytes.read()).decode('ascii')
                return {'src': f'data:{image.content_type};base64,{encoded}'}
            except Exception:
                return {}

    if len(file_bytes) == 0:
        raise DocxProcessingError('The uploaded file is empty. Please check the file and try again.')

    try:
        # Manual page breaks (Ctrl+Enter in Word) aren't understood by
        # mammoth at all - pre-mark them as plain-text sentinels first so
        # they survive conversion and can be split on below. No-op (returns
        # the same bytes) if the document has no manual page breaks.
        from docx_pages import inject_page_break_sentinels
        file_bytes = inject_page_break_sentinels(file_bytes)

        result = mammoth.convert_to_html(
            io.BytesIO(file_bytes),
            style_map=style_map,
            convert_image=mammoth.images.img_element(convert_image)
        )
    except Exception as e:
        err = str(e).lower()
        if 'zip' in err or 'bad magic' in err or 'not a zip' in err:
            raise DocxProcessingError('The file appears to be corrupted or is not a valid .docx file. Try re-saving it in Word as "Word Document (.docx)" and upload again.')
        if 'password' in err or 'encrypted' in err:
            raise DocxProcessingError('This document is password-protected. Remove the password in Word (File → Info → Protect Document) and try again.')
        raise DocxProcessingError(f'Could not read the document: {str(e)}')

    try:
        soup = BeautifulSoup(result.value, 'html.parser')

        # ── Strip inline styles from headings (CSS handles colors) ──
        for tag_name in ['h1', 'h2', 'h3', 'h4']:
            for tag in soup.find_all(tag_name):
                if 'style' in tag.attrs:
                    del tag.attrs['style']

        # ── Fix interrupted numbered lists ──────────────────────────
        _fix_interrupted_lists(soup)

        # ── Convert tables to Markdown ───────────────────────────────
        for table in soup.find_all('table'):
            rows = table.find_all('tr')
            if not rows:
                table.decompose()
                continue
            
            md_lines = []
            for i, tr in enumerate(rows):
                cells = tr.find_all(['td', 'th'])
                # Get cell text, replace newlines with space, escape pipe characters
                line = '| ' + ' | '.join(cell.get_text(separator=' ', strip=True).replace('\n', ' ').replace('|', '\\|') for cell in cells) + ' |'
                md_lines.append(line)
                
                # Add markdown header separator after the first row
                if i == 0:
                    sep = '|' + '|'.join('---' for _ in cells) + '|'
                    md_lines.append(sep)
            
            md_table = '\n'.join(md_lines)
            
            # Replace the table with a <pre> block for Quill
            pre = soup.new_tag('pre', attrs={'class': 'ql-syntax', 'spellcheck': 'false'})
            pre.string = md_table
            table.replace_with(pre)

        from docx_pages import split_nodes_into_pages

        chapters, pages_per_chapter = [], []
        current_title, current_nodes = None, []

        for tag in soup.children:
            if getattr(tag, 'name', None) == 'h1':
                if current_title is not None:
                    chapters.append(current_title)
                    pages_per_chapter.append(split_nodes_into_pages(current_nodes))
                current_title = tag.get_text(strip=True)
                current_nodes = []
            else:
                if str(tag).strip():
                    current_nodes.append(tag)

        if current_title is not None:
            chapters.append(current_title)
            pages_per_chapter.append(split_nodes_into_pages(current_nodes))
        elif current_nodes:
            chapters.append('Full Document')
            pages_per_chapter.append(split_nodes_into_pages(current_nodes))

        if not chapters:
            raise DocxProcessingError('No content was found in the document. Make sure the file has text and is not blank.')

        # Filter mammoth warnings — skip the tr/td/th ones we know are harmless
        warnings = [
            w.message for w in result.messages
            if not any(x in w.message for x in ['tr =>', 'td =>', 'th =>'])
        ]

        return {
            'chapters': chapters,
            # One entry per chapter, each a list of page HTML strings. A
            # chapter with no manual page breaks in the source doc still
            # comes back as a single-page list - callers should not assume
            # docx import always produces exactly one page per chapter.
            'pages': pages_per_chapter,
            'warnings': warnings
        }

    except DocxProcessingError:
        raise
    except Exception as e:
        raise DocxProcessingError(f'Document was read but could not be processed: {str(e)}')


@app.route('/admin/books/parse-docx', methods=['POST'])
@login_required
@admin_required
def admin_parse_docx():
    """
    Accepts a .docx upload and returns its parsed chapters/pages - see
    process_docx_bytes() for the actual conversion logic.
    Returns JSON: { chapters: [...], pages: [[...], ...], warnings: [...] }
    """
    f = request.files.get('docx_file')
    if not f:
        return jsonify({'error': 'No file was received. Please choose a .docx file and try again.'}), 400
    if not f.filename.lower().endswith('.docx'):
        return jsonify({'error': f'"{f.filename}" is not a Word document. Only .docx files are supported (not .doc, .pdf, or .odt).'}), 400

    try:
        result = process_docx_bytes(f.read())
        return jsonify(result)
    except DocxProcessingError as e:
        status = 500 if 'missing required libraries' in str(e) else 400
        return jsonify({'error': str(e)}), status


@app.route('/admin/books/import-google-doc', methods=['POST'])
@login_required
@admin_required
def admin_import_google_doc():
    """
    Same output shape as admin_parse_docx (chapters/pages/warnings) - pulls
    the doc as .docx via the Drive API first, then runs it through the exact
    same process_docx_bytes() pipeline. See google_docs_client.py.
    """
    data = request.get_json(silent=True) or {}
    doc_url = data.get('doc_url', '')
    if not doc_url.strip():
        return jsonify({'error': 'Paste a Google Docs link first.'}), 400

    from google_docs_client import GoogleDocsImportError, export_doc_as_docx

    try:
        file_bytes = export_doc_as_docx(doc_url)
        result = process_docx_bytes(file_bytes)
        return jsonify(result)
    except GoogleDocsImportError as e:
        return jsonify({'error': str(e)}), 400
    except DocxProcessingError as e:
        status = 500 if 'missing required libraries' in str(e) else 400
        return jsonify({'error': str(e)}), status
