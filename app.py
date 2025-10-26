
import os
import pandas as pd
from flask import Flask, request, jsonify, render_template, session, redirect, url_for, flash
from flask_session import Session  # type: ignore
from werkzeug.utils import secure_filename
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
import traceback
from datetime import datetime

# --- Configuration ---
UPLOAD_FOLDER = 'uploads_temp'
ALLOWED_EXTENSIONS = {'csv'}
DECIMAL_PLACES = 8  # For crypto amounts
CURRENCY_PLACES = 2 # For CAD values
CUTOFF_DATE_STR = '2024-06-25T00:00:00'  # Quebec/Federal 2024 budget cutoff

# --- Flask App Setup ---
app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'a-very-secret-key-for-development')

# Use server-side filesystem sessions (safer for larger data)
app.config['SESSION_TYPE'] = 'filesystem'
app.config['SESSION_PERMANENT'] = False
app.config['SESSION_USE_SIGNER'] = True
app.config['SESSION_FILE_DIR'] = './.flask_session/'
Session(app)

# Create required directories if they don't exist
for folder in [app.config['SESSION_FILE_DIR'], app.config['UPLOAD_FOLDER']]:
    os.makedirs(folder, exist_ok=True)

# --- Helper Functions ---
def allowed_file(filename):
    """Check if the uploaded file has an allowed extension."""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def quantize_decimal(value, places=DECIMAL_PLACES):
    """Convert a value to a Decimal with a specific number of places."""
    if value is None:
        return Decimal(0)
    if not isinstance(value, Decimal):
        try:
            value = Decimal(str(value))
        except (TypeError, ValueError, InvalidOperation):
            return Decimal(0)
    return value.quantize(Decimal('1e-' + str(places)), rounding=ROUND_HALF_UP)

def currency(value):
    """Format a value as a currency string for Jinja templates."""
    try:
        d = Decimal(str(value))
    except (ValueError, TypeError, InvalidOperation):
        d = Decimal(0)
    return f"{d.quantize(Decimal('1e-2'), rounding=ROUND_HALF_UP):,.2f}"

# Register the currency filter with Jinja
app.jinja_env.filters['currency'] = currency

def process_full_history(filepath):
    """
    Parses a complete Shakepay history CSV (English or French), computes
    Adjusted Cost Base (ACB) by asset, and identifies all taxable events.
    """
    # Mappings for French CSV files
    FRENCH_TO_ENGLISH_MAP = {
        "Date": "Date", "Montant débité": "Amount Debited", "Actif débité": "Asset Debited",
        "Montant crédité": "Amount Credited", "Actif crédité": "Asset Credited", "Valeur du marché": "Market Value",
        "Devise de valeur du marché": "Market Value Currency", "Coût comptable": "Book Cost",
        "Devise du coût comptable": "Book Cost Currency", "Type": "Type", "Taux au comptant": "Spot Rate",
        "Taux d'achat/de vente": "Buy / Sell Rate", "Description": "Description"
    }
    FRENCH_TO_ENGLISH_TYPES = {
        "Achat": "Buy", "Récompenses": "Reward", "Envoi": "Send", "Vente": "Sell",
        "Recevoir": "Receive", "Remise en bitcoins": "Reward", "Remises en Bitcoin": "Reward"
    }

    all_taxable_events = []
    summary_stats = {"total_rows": 0}

    try:
        # Detect language by peeking at the first line for French headers
        with open(filepath, 'r', encoding='utf-8-sig') as f:
            first_line = f.readline()
            is_french = '"Montant crédité"' in first_line

        df = pd.read_csv(filepath, dtype=str, keep_default_na=False, encoding='utf-8-sig')

        if is_french:
            df.rename(columns=FRENCH_TO_ENGLISH_MAP, inplace=True)
            if 'Type' in df.columns:
                df['Type'] = df['Type'].replace(FRENCH_TO_ENGLISH_TYPES)

        # Ensure required columns are present after potential renaming
        expected = ['Date', 'Type', 'Amount Debited', 'Asset Debited', 'Amount Credited', 'Asset Credited', 'Market Value']
        if not all(col in df.columns for col in expected):
            raise ValueError(f"Essential CSV columns are missing. Expected: {', '.join(expected)}")

        # Data cleaning and type conversion
        df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
        df.dropna(subset=['Date'], inplace=True)
        if df.empty:
            return [], None, None, summary_stats

        min_year = int(df['Date'].min().year)
        max_year = int(df['Date'].max().year)

        # Convert numeric columns, handling potential missing columns and commas
        for col in ['Amount Debited', 'Amount Credited', 'Market Value', 'Book Cost']:
            if col not in df.columns:
                df[col] = '0' # Add column if missing
            df[col] = pd.to_numeric(df[col].astype(str).str.replace(',', '.'), errors='coerce').fillna(0)

        df = df.sort_values('Date')

        acb_tracker = {}  # asset -> {'quantity': Decimal, 'total_cost': Decimal}
        cutoff_date = pd.Timestamp(CUTOFF_DATE_STR)

        for _, row in df.iterrows():
            summary_stats["total_rows"] += 1
            date = row['Date']
            tx_type = str(row.get('Type', '')).strip()

            asset_cred = str(row.get('Asset Credited', '')).upper()
            amt_cred = quantize_decimal(row.get('Amount Credited'))

            asset_deb = str(row.get('Asset Debited', '')).upper()
            amt_deb = quantize_decimal(row.get('Amount Debited'))

            market_value = quantize_decimal(row.get('Market Value'), CURRENCY_PLACES)
            book_cost = quantize_decimal(row.get('Book Cost'), CURRENCY_PLACES)

            # --- Acquisitions (Buy, Reward, Receive) -> Increase ACB ---
            if tx_type in ['Buy', 'Reward', 'Receive'] and amt_cred > 0 and asset_cred:
                # Use Market Value as the cost; fall back to Book Cost if unavailable
                cost = market_value if market_value > 0 else book_cost
                if asset_cred not in acb_tracker:
                    acb_tracker[asset_cred] = {'quantity': Decimal(0), 'total_cost': Decimal(0)}
                
                acb_tracker[asset_cred]['quantity'] += amt_cred
                acb_tracker[asset_cred]['total_cost'] += cost

                # Rewards are also taxable income upon receipt
                if tx_type == 'Reward':
                    all_taxable_events.append({
                        'date': date, 'type': 'reward', 'asset': asset_cred,
                        'amount': amt_cred, 'income': cost,
                        'description': row.get('Description', '')
                    })

            # --- Dispositions (Sell, Send) -> Reduce ACB & Realize Gain/Loss ---
            elif tx_type in ['Sell', 'Send'] and amt_deb > 0 and asset_deb:
                if asset_deb not in acb_tracker or acb_tracker[asset_deb]['quantity'] <= 0:
                    continue # Skip if we have no record of this asset

                current_qty = acb_tracker[asset_deb]['quantity']
                amount_disposed = min(amt_deb, current_qty)

                # Calculate average cost per unit
                acb_per_unit = acb_tracker[asset_deb]['total_cost'] / current_qty
                cost_of_disposed = quantize_decimal(amount_disposed * acb_per_unit, CURRENCY_PLACES)
                gain_loss = quantize_decimal(market_value - cost_of_disposed, CURRENCY_PLACES)

                all_taxable_events.append({
                    'date': date, 'type': 'disposition', 'asset': asset_deb,
                    'amount': amount_disposed, 'proceeds': market_value,
                    'cost_base': cost_of_disposed, 'gain_loss': gain_loss,
                    'period': 'after_cutoff' if date >= cutoff_date else 'before_cutoff'
                })

                # Update ACB tracker
                acb_tracker[asset_deb]['quantity'] -= amount_disposed
                acb_tracker[asset_deb]['total_cost'] -= cost_of_disposed

        return all_taxable_events, min_year, max_year, summary_stats

    except Exception as e:
        traceback.print_exc()
        raise ValueError(f"Error processing CSV: {e}")

def calculate_report_for_year(all_taxable_events, tax_year):
    """Filters events for a specific tax year and calculates summaries."""
    gains_losses = {'before_cutoff': Decimal(0), 'after_cutoff': Decimal(0)}
    total_reward_income = Decimal(0)
    dispositions_in_year, rewards_in_year = [], []

    for event in all_taxable_events:
        # Convert date string from session back to datetime object
        event_date = pd.to_datetime(event.get('date'))
        if event_date.year != tax_year:
            continue

        if event.get('type') == 'disposition':
            dispositions_in_year.append(event)
            gains_losses[event['period']] += Decimal(str(event['gain_loss']))
        elif event.get('type') == 'reward':
            rewards_in_year.append(event)
            total_reward_income += Decimal(str(event['income']))

    tax_summary = {
        'before_cutoff': quantize_decimal(gains_losses['before_cutoff'], CURRENCY_PLACES),
        'after_cutoff': quantize_decimal(gains_losses['after_cutoff'], CURRENCY_PLACES),
        'reward_income': quantize_decimal(total_reward_income, CURRENCY_PLACES)
    }
    year_stats = {
        'disposition_count': len(dispositions_in_year),
        'reward_count': len(rewards_in_year),
        'total_gain_loss': tax_summary['before_cutoff'] + tax_summary['after_cutoff']
    }
    return tax_summary, year_stats, dispositions_in_year, rewards_in_year

# --- Flask Routes ---
@app.route('/')
def index():
    """Render the main upload page."""
    return render_template('index.html', current_year=datetime.now().year)

@app.route('/upload', methods=['POST'])
def upload():
    """Handle file upload, process it, and store results in session."""
    if 'file' not in request.files:
        return jsonify({'error': 'No file part in the request.'}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No file selected for uploading.'}), 400
    
    if file and file.filename and allowed_file(file.filename):
        filename = secure_filename(file.filename)
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        try:
            file.save(filepath)
            all_events, min_year, max_year, summary_stats = process_full_history(filepath)
            if min_year is None or max_year is None:
                return jsonify({'error': 'Could not determine the date range. Check the "Date" column in your file.'}), 400

            # Make events JSON-serializable for session storage
            serializable_events = []
            for ev in all_events:
                ev_copy = ev.copy()
                if isinstance(ev_copy.get('date'), pd.Timestamp):
                    ev_copy['date'] = ev_copy['date'].isoformat()
                for key, value in list(ev_copy.items()):
                    if isinstance(value, Decimal):
                        ev_copy[key] = str(value)
                serializable_events.append(ev_copy)

            # Store processed data in the session
            session['all_taxable_events'] = serializable_events
            session['original_filename'] = filename
            session['min_year'] = int(min_year)
            session['max_year'] = int(max_year)
            session['summary_stats'] = summary_stats

            return jsonify({'next_url': url_for('select_year_page')})
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': f'An unexpected server error occurred: {e}'}), 500
    
    return jsonify({'error': 'Invalid file type. Only CSV files are allowed.'}), 400

@app.route('/select_year_page')
def select_year_page():
    """Render the page for selecting a tax year."""
    filename = session.get('original_filename')
    min_year = session.get('min_year')
    max_year = session.get('max_year')

    if not all([filename, min_year, max_year]):
        flash('File processing data not found in session. Please upload your file again.', 'error')
        return redirect(url_for('index'))

    assert min_year is not None
    assert max_year is not None
    available_years = list(range(min_year, max_year + 1))
    return render_template('select_year.html', filename=filename, available_years=available_years, current_year=datetime.now().year)

@app.route('/results', methods=['POST'])
def results():
    """Generate and display the final tax report."""
    tax_year_str = request.form.get('tax_year')
    if not tax_year_str:
        flash('Please select a tax year.', 'error')
        return redirect(url_for('select_year_page'))

    all_events = session.get('all_taxable_events', [])
    if not all_events:
        flash('Session has expired or data is missing. Please upload your file again.', 'error')
        return redirect(url_for('index'))
    
    cutoff_date = datetime.fromisoformat(CUTOFF_DATE_STR)

    if tax_year_str == 'all':
        min_year = session.get('min_year')
        max_year = session.get('max_year')
        assert min_year is not None
        assert max_year is not None
        total_gains = Decimal(0)
        total_rewards = Decimal(0)
        for year in range(min_year, max_year + 1):
            summary, _, _, _ = calculate_report_for_year(all_events, year)
            total_gains += summary['before_cutoff'] + summary['after_cutoff']
            total_rewards += summary['reward_income']
        
        context = {
            'tax_year': 'All Years',
            'is_all_years_report': True,
            'summary': {'total_gain_loss': total_gains, 'total_reward_income': total_rewards},
            'cutoff_date': cutoff_date,
            'current_year': datetime.now().year
        }
        return render_template('results.html', **context)
    else:
        tax_year = int(tax_year_str)
        tax_summary, year_stats, dispositions, rewards = calculate_report_for_year(all_events, tax_year)
        
        context = {
            'tax_year': tax_year,
            'is_all_years_report': False,
            'tax_summary': tax_summary,
            'year_stats': year_stats,
            'dispositions': dispositions,
            'rewards': rewards,
            'cutoff_date': cutoff_date,
            'current_year': datetime.now().year
        }
        return render_template('results.html', **context)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=False, host='0.0.0.0', port=port)
