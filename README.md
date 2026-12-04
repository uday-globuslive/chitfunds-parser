# Chitfunds Parser

A multi-user FastAPI application for OCR-assisted chit-fund transaction records.

## Features

- User signup and login
- Complete data isolation per account
- Chit management
- Image upload and database storage
- Tesseract OCR review workflow
- Manual create and edit forms
- Image downloads
- CSV export including shared-payment totals, participating chits, and notes
- PostgreSQL database

## Start with Docker

1. Copy `.env.example` to `.env`.
2. Set a strong `SESSION_SECRET`.
3. Run `docker compose up --build`.
4. Open `http://localhost:8000`.

## Local start without Docker

1. Create a virtual environment.
2. Install requirements.
3. Start PostgreSQL and set `DATABASE_URL` in `.env`.
4. Run `uvicorn app.main:app --reload`.

Install Tesseract locally and set `TESSERACT_CMD` if it is not found automatically.

## Shared payments

Select additional chits in **Also record for** when uploading an image. The review
page shows the OCR combined payment total (editable if OCR missed or misread it)
and a portion field for each selected chit. The remaining balance updates as you
enter amounts. Saving requires all portions to match the total and updates the
payment date, transaction ID, status, and allocations for all participating chits.
Each chit counts only its own portion in recorded payments.

CSV exports include a **Shared Payment** column such as
`67480.00 paid for Chit 2 and Chit 3`, plus a **Notes** column for existing comments.
For older records, exports recognize the exact same stored image across multiple
chits in the same account. The combined total is the sum of the recorded portions;
missing portions or duplicate records for a chit are marked **total needs review**
instead of guessing a total. Matching filenames or transaction IDs alone are not
used. Existing amounts and notes are unchanged.

Only new shared uploads have linked allocations and the combined-total field.
On startup, existing PostgreSQL databases receive the new shared-payment columns
automatically.
