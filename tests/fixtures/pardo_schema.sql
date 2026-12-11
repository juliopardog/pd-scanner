-- pardo.db schema (Julio's bot store), copied for the importer tests.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS opportunities (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  solicitation_number TEXT NOT NULL UNIQUE COLLATE NOCASE,
  title TEXT,
  agency TEXT,
  office TEXT,
  official_url TEXT,
  opp_type TEXT,                 -- Solicitation, Combined Synopsis/Solicitation, Sources Sought, RFI, Presolicitation, OTA/RAPID, State/Local RFQ...
  naics TEXT,
  psc TEXT,
  set_aside TEXT,                -- SAM code (SBA, SDVOSBC, VSA...) or text
  place_of_performance TEXT,
  est_value REAL,
  contract_structure TEXT,       -- FFP, IDIQ, BPA call, T&M, OTA...
  posted_date TEXT,              -- ISO 8601
  questions_deadline TEXT,       -- ISO 8601 with offset
  site_visit_date TEXT,
  site_visit_mandatory INTEGER CHECK (site_visit_mandatory IN (0,1) OR site_visit_mandatory IS NULL),
  due_datetime TEXT,             -- ISO 8601 with offset
  due_timezone TEXT,             -- as stated in solicitation, e.g. America/New_York
  amendment_count INTEGER NOT NULL DEFAULT 0,
  co_name TEXT,
  co_email TEXT,
  lane TEXT CHECK (lane IN ('A','B','C','D','E') OR lane IS NULL),
  status TEXT NOT NULL DEFAULT 'DISCOVERED' CHECK (status IN (
    'DISCOVERED','VERIFYING','GATED_OUT','QUALIFIED','ANALYZING','REVIEW_WITH_JULIO',
    'BID_APPROVED','PREPARING','READY_TO_SUBMIT','SUBMITTED','AWARDED','LOST','NO_BID','CANCELLED')),
  gate_result TEXT CHECK (gate_result IN ('PASS','FAIL','CONDITIONAL','PENDING') OR gate_result IS NULL),
  gate_notes TEXT,
  score INTEGER CHECK (score BETWEEN 0 AND 100 OR score IS NULL),
  est_revenue REAL,
  est_cost REAL,
  est_gross_profit REAL,
  est_margin REAL,               -- fraction, e.g. 0.25
  max_cash_exposure REAL,
  major_risks TEXT,
  required_docs TEXT,
  missing_info TEXT,
  next_action TEXT,
  next_deadline TEXT,
  owner TEXT,                    -- command | opportunity_desk | bid_desk | capture | julio
  confidence TEXT CHECK (confidence IN ('HIGH','MEDIUM','LOW') OR confidence IS NULL),
  source TEXT,                   -- where the record's facts came from (URL / file)
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS opportunity_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
  field TEXT NOT NULL,
  old_value TEXT,
  new_value TEXT,
  changed_by TEXT NOT NULL,
  reason TEXT,
  ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
  filename TEXT NOT NULL,
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  source_url TEXT,
  downloaded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  amendment_no INTEGER,          -- NULL/0 = original solicitation
  UNIQUE (opp_id, sha256)
);

CREATE TABLE IF NOT EXISTS rejections (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
  reason_code TEXT NOT NULL CHECK (reason_code IN (
    'TOO_LARGE', 'CAPITAL', 'PAST_PERFORMANCE', 'LICENSE', 'BONDING', 'DEADLINE',
    'SITE_VISIT_MISSED', 'LOW_MARGIN', 'OUTSIDE_CAPABILITY', 'SUBCONTRACTING_LIMIT', 'GEOGRAPHY', 'CERTIFICATION',
    'UNCLEAR_SCOPE', 'HIGH_RISK', 'NAICS_SIZE_MISMATCH', 'VALUE_TOO_SMALL', 'CLEARANCE_REQUIRED', 'TOO_MANY_TRADES',
    'CAPACITY_CONFLICT', 'INCUMBENT_ADVANTAGE', 'BRAND_NAME_NO_ACCESS', 'INSURANCE_REQUIREMENT', 'CANCELLED_BY_AGENCY', 'DUPLICATE',
    'INFO_ONLY_NOTICE', 'OTHER')),
  note TEXT,
  rejected_by TEXT,
  date TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS suppliers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  category TEXT,                 -- flooring materials, IT hardware, etc.
  contact_name TEXT, email TEXT, phone TEXT, website TEXT, location TEXT,
  terms TEXT,                    -- net-30, COD, credit line
  lead_time_notes TEXT,
  taa_compliant INTEGER,         -- 1/0/NULL unknown
  last_quote_date TEXT,
  quote_valid_until TEXT,
  notes TEXT,
  source TEXT, confidence TEXT CHECK (confidence IN ('HIGH','MEDIUM','LOW') OR confidence IS NULL),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS subcontractors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  trade TEXT,
  crew_size TEXT,
  service_area TEXT,
  relationship TEXT,             -- e.g. family-connected (affiliation review needed)
  small_business_status TEXT,    -- size/socioeconomic status for limitations-on-subcontracting math
  sam_registered TEXT,           -- yes/no/unknown
  uei TEXT,
  licenses TEXT,
  insurance TEXT,
  insurance_expires TEXT,
  rates TEXT,
  availability TEXT,
  davis_bacon_experience TEXT,
  contact_name TEXT, email TEXT, phone TEXT,
  notes TEXT,
  source TEXT, confidence TEXT CHECK (confidence IN ('HIGH','MEDIUM','LOW') OR confidence IS NULL),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  organization TEXT,
  role TEXT,                     -- CO, contract specialist, small business specialist, prime BD, APEX counselor...
  email TEXT, phone TEXT,
  opp_id INTEGER REFERENCES opportunities(id) ON DELETE SET NULL,
  last_contact TEXT,
  notes TEXT,
  source TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS bids_outcomes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
  bid_amount REAL,
  submitted_at TEXT,
  govt_estimate REAL,
  award_amount REAL,
  winner TEXT,
  winner_uei TEXT,
  competitor_count INTEGER,
  outcome TEXT CHECK (outcome IN ('PENDING','WON','LOST','CANCELLED','NO_AWARD') OR outcome IS NULL),
  reason_lost TEXT,
  price_difference REAL,
  technical_weaknesses TEXT,
  difficult_requirements TEXT,
  -- performance (filled after completion)
  est_cost REAL, actual_cost REAL,
  est_labor_hours REAL, actual_labor_hours REAL,
  expected_margin REAL, actual_margin REAL,
  execution_problems TEXT,
  customer_feedback TEXT,
  notes TEXT,
  source TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS deadlines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  opp_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('QUESTIONS','SITE_VISIT','DUE','AMENDMENT_ACK','ORAL','OTHER')),
  datetime TEXT NOT NULL,        -- ISO 8601 with offset
  timezone TEXT,
  description TEXT,
  source TEXT,
  alert_7d_sent INTEGER NOT NULL DEFAULT 0,
  alert_72h_sent INTEGER NOT NULL DEFAULT 0,
  alert_24h_sent INTEGER NOT NULL DEFAULT 0,
  alert_4h_sent INTEGER NOT NULL DEFAULT 0,
  UNIQUE (opp_id, kind, datetime)
);

CREATE INDEX IF NOT EXISTS idx_opp_status ON opportunities(status);
CREATE INDEX IF NOT EXISTS idx_hist_opp ON opportunity_history(opp_id);
CREATE INDEX IF NOT EXISTS idx_dead_dt ON deadlines(datetime);

CREATE TRIGGER IF NOT EXISTS trg_opp_updated AFTER UPDATE ON opportunities
FOR EACH ROW WHEN NEW.updated_at = OLD.updated_at
BEGIN
  UPDATE opportunities SET updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = NEW.id;
END;

-- (the seed row of the real file is left out of this test copy)

-- ---------------------------------------------------------------------------
-- Market intelligence (added 2026-10-10). Owner: capture (plus command/julio).
-- Write only via pardo.py award-* / competitor-* commands (enforced by TABLE_OWNERS).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS awards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  award_key TEXT NOT NULL UNIQUE COLLATE NOCASE,  -- USASpending contract_award_unique_key (PIID alone is not unique)
  piid TEXT,
  parent_idv_piid TEXT,
  notice_id TEXT,                -- SAM noticeId / solicitation identifier when public
  agency TEXT,                   -- awarding agency
  sub_agency TEXT,               -- awarding sub-agency
  office_code TEXT,              -- awarding office code exactly as USASpending gives it
  office_name TEXT,
  naics TEXT,
  psc TEXT,
  pop_city TEXT, pop_state TEXT, pop_zip TEXT,
  winner_name TEXT,
  winner_uei TEXT,
  winner_parent_name TEXT,
  amount REAL,                   -- total obligated to date
  potential_value REAL,          -- base + all options
  number_of_offers INTEGER,      -- when public
  award_date TEXT,               -- base action date
  start_date TEXT,
  end_date TEXT,                 -- current end date
  potential_end_date TEXT,
  set_aside TEXT,
  award_type TEXT,
  description TEXT,
  opp_id INTEGER REFERENCES opportunities(id) ON DELETE SET NULL,
  recompete_watch_date TEXT,     -- end_date minus 120 days, when tracked
  source_url TEXT,
  logged_by TEXT,
  logged_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_awards_uei ON awards(winner_uei);
CREATE INDEX IF NOT EXISTS idx_awards_office ON awards(office_code);
CREATE INDEX IF NOT EXISTS idx_awards_end ON awards(end_date);

CREATE TABLE IF NOT EXISTS competitors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  uei TEXT UNIQUE COLLATE NOCASE,
  naics_list TEXT,               -- e.g. "236220:41, 541512:3"
  states TEXT,
  award_count INTEGER,
  total_obligated REAL,
  median_award REAL,             -- "typical" size
  min_award REAL, max_award REAL,
  agencies_held TEXT,
  offices_held TEXT,             -- "office_code office_name (n)"
  first_award_date TEXT, last_award_date TEXT,
  win_rate_note TEXT,            -- win rates are NOT public in USASpending; note what is known (e.g. avg offers)
  source TEXT,
  updated_by TEXT,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
