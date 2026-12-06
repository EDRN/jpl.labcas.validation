# encoding: utf-8

'''🛂 EDRN DICOM Validation.

Scans a folder of DICOM files and checks for PHI/PII (or as Heather likes to call it, "de-id", which
is clumsy as you're checking if de-identification happened by evidence of finding PHI or PII), and also
checks compliance with the EDRN core and MR requirements for DICOM tags.

To run this:

    validate-dicom-files \
        --url https://localhost:8984/solr/ \
        --output /labcas-data/labcas-backend/reports/edrn/COLLECTION \
        /labca-data/labcas-backend/archive/edrn/COLLECTION

The idea is to build a "filesystem database" of CSV files from each COLLECTION in `/labcas-data/labcas-backend/reports/edrn/COLLECTION`.

N.B.: This program generates enormous temporary files; you may wish to set `TMPDIR` to a directory on a spacious filesystem.

Later, you can then run:

    summarize-validation-reports /labcas-data/labcas-backend/reports/edrn

to write ``summary.csv`` and ``phi.csv`` into each collection folder.
'''

from ._argparse import add_standard_argparse_options
from ._classes import Report
from ._files import PotentialFile
from ._findings import Finding, ErrorFinding
from ._profiles import get_profile, ProfileName, PROFILES
from ._functions import check_directory, iterate_paths
from .const import PHI_PII_THRESHOLD, MINIMUM_MR_LOC_ROWS, MINIMUM_MR_LOC_COLUMNS
from .phi_pii_recognizers import PHI_PII_RECOGNIZERS, DEFAULT_PHI_PII_RECOGNIZER, check_ocr_availability
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import cpu_count, get_context
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm
from pydicom import datadict
from pydicom.tag import Tag, BaseTag
from typing import Iterable
import argparse, csv, json, sys, logging, os, pydicom, pysolr, os.path, re, tempfile, sqlite3, threading, traceback, humanize, warnings


__doc__ = '🛂 EDRN DICOM Validation: check for PHI/PII and compliance with EDRN core and MR requirements for DICOM tags'
__copyright__ = 'Copyright © 2025–2026 California Institute of Technology'
__license__ = 'Apache 2.0'
_recognizer = None  # The one recognizer we'll need for all workers for all files
_skip_dicom_validation = False  # When True, skip profile tag validation in _scan_one
_logger = logging.getLogger(__name__)
_db_path = None  # Path to SQLite database for storing findings
_db_lock = None  # Lock for database access (thread lock in single-process; shared process lock in multi-process)
_default_showwarning = warnings.showwarning


def _configure_logging(loglevel: int, log_file: str | None = None, console_level: int | None = None):
    '''Configure logging so console output does not corrupt tqdm progress bars.'''
    formatter = logging.Formatter('%(levelname)s %(message)s')
    handlers: list[logging.Handler] = []

    if log_file:
        log_directory = os.path.dirname(os.path.abspath(log_file))
        os.makedirs(log_directory, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler.setLevel(loglevel)
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)

    console_handler = logging.StreamHandler()
    if console_level is None:
        console_level = logging.ERROR if log_file else loglevel
    console_handler.setLevel(console_level)
    console_handler.setFormatter(formatter)
    handlers.append(console_handler)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(min(handler.level for handler in handlers))
    for handler in handlers:
        root_logger.addHandler(handler)

    if log_file:
        warnings.showwarning = _showwarning_without_pydicom
    else:
        warnings.showwarning = _default_showwarning


def _showwarning_without_pydicom(message, category, filename, lineno, file=None, line=None):
    '''Suppress pydicom's stderr warning copy; pydicom also logs these messages.'''
    normalized = filename.replace('\\', '/')
    if '/pydicom/' in normalized:
        return
    _default_showwarning(message, category, filename, lineno, file=file, line=line)


def _score_type(value: str) -> float:
    '''Validate that the score is between 0.0 and 1.0 (inclusive).'''
    try:
        score = float(value)
        if not (0.0 <= score <= 1.0):
            raise argparse.ArgumentTypeError(f'{value} is not in the range [0.0, 1.0]')
        return score
    except ValueError:
        raise argparse.ArgumentTypeError(f'{value} is not a valid floating point number')


_tag_spec_re = re.compile(r'^\(?\s*(?:0[xX])?([0-9a-fA-F]{1,4})\s*,\s*(?:0[xX])?([0-9a-fA-F]{1,4})\s*\)?$')


def _tag_spec_type(value: str) -> BaseTag:
    '''Parse a DICOM tag specifier into a `Tag`.

    The specifier may be a tag keyword (e.g. ``PatientID``) or a ``(group,element)`` hex ID such as
    ``0010,0020`` or ``(0010,0020)``.
    '''
    stripped = value.strip()
    match = _tag_spec_re.match(stripped)
    if match:
        group, element = int(match.group(1), 16), int(match.group(2), 16)
        return Tag(group, element)
    tag = datadict.tag_for_keyword(stripped)
    if tag is None:
        raise argparse.ArgumentTypeError(
            f'{value!r} is not a recognized DICOM tag keyword or a (group,element) hex ID such as 0010,0020'
        )
    return Tag(tag)


def _tag_display_name(tag: BaseTag) -> str:
    '''Return a human-friendly display name for a DICOM tag, for use as a CSV column header.'''
    keyword = datadict.keyword_for_tag(tag)
    return keyword if keyword else str(tag)


def _dedupe_tags(tags: list[BaseTag] | None) -> list[BaseTag]:
    '''Return tags in first-seen order, dropping later duplicates.'''
    if not tags:
        return []
    seen: set[BaseTag] = set()
    unique: list[BaseTag] = []
    for tag in tags:
        if tag in seen:
            continue
        seen.add(tag)
        unique.append(tag)
    return unique


def _init_worker(
    recognizer_name: str, recognizer_args: dict, db_path: str = None, db_write_lock=None, quiet_console: bool = False
):
    '''Initialize the worker by instantiating the global recognizer by name and its needed arguments.
    
    Args:
        recognizer_name: Name of the recognizer to use
        recognizer_args: Dictionary of arguments for the recognizer
        db_path: Optional path to SQLite database (None for single-process mode)
        db_write_lock: Optional shared lock for serializing DB writes across processes (required when db_path is set)
    '''
    global _recognizer, _skip_dicom_validation, _db_path, _db_lock
    # Configure logging for this worker process to match the parent process
    console_level = logging.ERROR if quiet_console else None
    _configure_logging(recognizer_args.get('loglevel', logging.INFO), recognizer_args.get('log_file'), console_level)
    _recognizer = PHI_PII_RECOGNIZERS[recognizer_name](argparse.Namespace(**recognizer_args))
    _skip_dicom_validation = recognizer_args.get('skip_dicom_validation', False)
    _db_path = db_path
    _db_lock = db_write_lock if db_path else None  # Shared cross-process lock when using database


def _write_finding_to_db(conn: sqlite3.Connection, finding: Finding):
    '''Write a single finding to the database.'''
    # Get database fields from the finding object itself (polymorphic call)
    finding_type, description, pattern, index, tag_obj = finding.generate_database_fields()
    
    # Serialize tag as "group,element" string for storage
    tag_str = None
    if tag_obj:
        tag_str = f'{tag_obj.group},{tag_obj.element}'
    
    conn.execute('''
        INSERT INTO findings (
            file_path, site_id, event_id, file_name, profile_name, sop_class_uid,
            study_instance_uid, series_instance_uid,
            finding_type, value, score, tag, description, pattern, index_val,
            extra_reporting_values
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        finding.file.path,
        finding.file.site_id,
        finding.file.event_id,
        finding.file.file_name,
        finding.file.report_profile_name,
        finding.file.sop_class_uid,
        finding.file.study_instance_uid,
        finding.file.series_instance_uid,
        finding_type,
        finding.value,
        finding.score,
        tag_str,
        description,
        pattern,
        index,
        json.dumps(finding.file.extra_reporting_values or []),
    ))


def _scan_one(potential_file: PotentialFile, for_new_data: bool = False) -> int | list[Finding]:
    '''Scan a single file with the global recognizer and all the validators.
    
    Returns:
        - If db_path is set: number of findings written to the database (int)
        - If db_path is None: list of Finding objects (for single-process mode)
    '''
    try:
        profile_name = potential_file.profile_name(for_new_data)
        potential_file._update_report_profile_name(for_new_data)
        if profile_name is None or profile_name in (ProfileName.GENERIC, ProfileName.NULL, ProfileName.MISSING_IMAGE_TYPE):
            # For files we can parse as DICOM, report unrecognized profile (e.g., garbled SOPClassUID).
            # For non-DICOM or unreadable files, continue to skip and keep reports DICOM-focused.
            if potential_file.is_readable_dicom():
                _logger.warning('🤷 Reporting file %s because it is DICOM but does not match a recognized profile', potential_file)
                findings = [ErrorFinding(
                    file=potential_file,
                    value='FAIL! Cannot determine profile',
                    score=1.0,
                    error_message='DICOM file does not match a recognized profile (for example, garbled SOPClassUID)'
                )]
            else:
                _logger.warning('🤷 Skipping file %s because it is not readable as DICOM (excluding from report)', potential_file)
                findings = []
        else:
            profile = get_profile(profile_name)
            if potential_file.file_size < profile.minimum_file_size:
                # File size heuristic: only for recognized DICOM files; non-DICOM files are handled above
                _logger.warning('🤷 Skipping file %s because it is unexpectedly small', potential_file)
                humanized = humanize.naturalsize(potential_file.file_size)
                findings = [ErrorFinding(
                    file=potential_file,
                    value=f'FAIL! File is unexpectedly small ({humanized})',
                    score=1.0,
                    error_message=f'Skipping file because it is unexpectedly small; file size is {potential_file.file_size} bytes but require a minimum of {profile.minimum_file_size} bytes'
                )]
            # See https://github.com/EDRN/jpl.labcas.validation/issues/31#issuecomment-4256524804;
            # These should not be skipped … not sure why the spreadsheet even calls them out
            # elif profile_name in (ProfileName.MR_LOC, ProfileName.MR_LOC_NEW) and (potential_file.rows < MINIMUM_MR_LOC_ROWS or potential_file.columns < MINIMUM_MR_LOC_COLUMNS):
            #     _logger.warning('🖼️ Skipping file %s because it is a small matrix helper file', potential_file)
            #     findings = []
            else:
                # Okay, full validation time
                findings: set[Finding] = set()
                findings.update(_recognizer.recognize(potential_file))

                if not _skip_dicom_validation:
                    findings.update(profile.validate(potential_file))
                findings = list(findings)

        if _db_path is None:
            # Single-process mode: return findings directly
            return findings
        
        # Multi-process mode: write findings to database
        if findings:
            # Serialize writes across all worker processes so only one writes at a time
            with _db_lock:
                conn = sqlite3.connect(_db_path, timeout=30.0)
                try:
                    conn.execute('PRAGMA journal_mode=WAL')
                    for finding in findings:
                        _write_finding_to_db(conn, finding)
                    conn.commit()
                    return len(findings)
                finally:
                    conn.close()
        return 0
    except pydicom.errors.InvalidDicomError as ex:
        _logger.error('🤷 Ignoring invalid DICOM file: %s', potential_file)
        return [] if _db_path is None else 0
    except IOError as ex:
        _logger.error('💥 Problem reading file %s: %s', potential_file, ex)
        return [] if _db_path is None else 0
    except Exception as ex:
        _logger.error('💥 Unexpected error processing file %s: %s', potential_file, ex)
        _logger.error(traceback.format_exc())
        return [] if _db_path is None else 0


def _create_findings_db(db_path: str):
    '''Create the findings database schema.'''
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS findings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                site_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                file_name TEXT NOT NULL,
                profile_name TEXT,
                sop_class_uid TEXT,
                study_instance_uid TEXT,
                series_instance_uid TEXT,
                finding_type TEXT NOT NULL,
                value TEXT NOT NULL,
                score REAL NOT NULL,
                tag TEXT,
                description TEXT,
                pattern TEXT,
                index_val INTEGER,
                extra_reporting_values TEXT
            )
        ''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_file_path ON findings(file_path)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_site_event ON findings(site_id, event_id)')
        conn.execute('PRAGMA journal_mode=WAL')
        conn.commit()
    finally:
        conn.close()


def validate_pool(
    recognizer_name: str, args: argparse.Namespace, concurrency: int, file_generator,
    for_new_data: bool = False
) -> tuple[str, int]:
    '''Validate the DICOM files using a pool of workers.
    
    The `file_generator` function is a callable that returns an iterable of paths to the
    DICOM files.
    
    Findings are written to a SQLite database by worker processes to reduce memory usage.
    
    Returns:
        Tuple of (database_path, total_findings_count)
    '''
    args_dict = vars(args)
    
    # Create a temporary SQLite database for findings
    db_file = tempfile.NamedTemporaryFile(prefix='labcas_validation_findings_', suffix='.db', delete=False)
    db_path = db_file.name
    db_file.close()
    _logger.debug('📁 Using SQLite database for findings: %s', db_path)
    
    # Create the database schema
    _create_findings_db(db_path)
    
    # Use a process-shared lock from multiprocessing context instead of Manager().
    # This avoids spinning up a manager server process and related tempdir cleanup.
    ctx = get_context()
    db_write_lock = ctx.Lock()
    try:
        with ProcessPoolExecutor(
            max_workers=concurrency,
            initializer=_init_worker,
            initargs=(recognizer_name, args_dict, db_path, db_write_lock, True),
        ) as executor:
            futures = [executor.submit(_scan_one, p, for_new_data) for p in file_generator()]
            total_findings = 0
            try:
                completed = as_completed(futures, timeout=None)
                with tqdm(completed, total=len(futures), desc='Validating files', unit='file', dynamic_ncols=True) as progress:
                    for future in progress:
                        count = future.result()
                        total_findings += count
            except KeyboardInterrupt:
                # executor will clean up children on context exit
                pass
        
        _logger.info('📊 Processed %d findings, stored in database', total_findings)
        return db_path, total_findings
    except Exception as ex:
        # Clean up database on error
        try:
            os.remove(db_path)
        except Exception:
            pass
        raise


def validate_single(
    recognizer_name: str, args: argparse.Namespace, file_generator, for_new_data: bool = False
) -> list[Finding]:
    '''Validate the DICOM files using in the current process.
    
    The `file_generator` function is a callable that returns an iterable of paths to the DICOM
    files.
    '''
    _init_worker(recognizer_name, vars(args), db_path=None)  # No database for single-process mode
    results: list[Finding] = []
    for path in tqdm(file_generator(), desc='Validating files', unit='file', dynamic_ncols=True):
        findings = _scan_one(path, for_new_data)
        if isinstance(findings, list):
            results.extend(findings)
    return results


def _create_non_solr_paths_iterator(
    directory: str,
    site_id: str | None = None,
    event_id_tag: BaseTag | None = None,
    extra_reporting_tags: list[BaseTag] | None = None,
):
    '''Create a function that iterates over the paths in the given directory.'''
    _logger.info('🔍 Creating non-Solr paths iterator for %s', directory)
    if site_id:
        _logger.info('🔍 Using overridden site ID %s', site_id)

    def _iterate() -> Iterable[PotentialFile]:
        for path in iterate_paths(directory):
            yield PotentialFile(
                path,
                site_id=site_id,
                event_id_tag=event_id_tag,
                extra_reporting_tags=extra_reporting_tags,
            )
    return _iterate


# Skip-list CSV columns matched against Solr file documents (basename of File Path → name).
_SKIP_LIST_REQUIRED_COLUMNS = (
    'Site ID', 'Event ID', 'File Path', 'Study Instance UID', 'Series Instance UID',
)
SkipListKey = tuple[str, str, str, str, str]


def _load_skip_list(path: str) -> set[SkipListKey]:
    '''Load a skip-list CSV into a set of (site, event, basename, study UID, series UID) keys.

    Rows missing any of the five required fields are ignored with a warning so a blank cell
    cannot exempt unrelated files. Duplicate rows collapse in the set.
    '''
    keys: set[SkipListKey] = set()
    incomplete = 0
    try:
        with open(path, newline='', encoding='utf-8') as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise ValueError(f'{path} has no header row')
            missing = [column for column in _SKIP_LIST_REQUIRED_COLUMNS if column not in reader.fieldnames]
            if missing:
                raise ValueError(f'{path} is missing required columns: {", ".join(missing)}')

            for row_number, row in enumerate(reader, start=2):
                site_id = (row.get('Site ID') or '').strip()
                event_id = (row.get('Event ID') or '').strip()
                file_path = (row.get('File Path') or '').strip()
                study_uid = (row.get('Study Instance UID') or '').strip()
                series_uid = (row.get('Series Instance UID') or '').strip()
                basename = os.path.basename(file_path) if file_path else ''
                if not (site_id and event_id and basename and study_uid and series_uid):
                    incomplete += 1
                    _logger.warning(
                        '⚠️ Skip-list row %d in %s is incomplete; ignoring', row_number, path,
                    )
                    continue
                keys.add((site_id, event_id, basename, study_uid, series_uid))
    except OSError as ex:
        raise ValueError(f'Cannot read skip-list file {path}: {ex}') from ex

    if incomplete:
        _logger.warning('⚠️ Ignored %d incomplete skip-list row(s) in %s', incomplete, path)
    _logger.info('🔍 Loaded %d skip-list entr%s from %s', len(keys), 'y' if len(keys) == 1 else 'ies', path)
    return keys


def _create_solr_paths_iterator(
    solr_url: str, scan_directory: str, collection_directory: str, batch_size: int = 100,
    site_id_override: str | None = None, event_id_tag: BaseTag | None = None,
    extra_reporting_tags: list[BaseTag] | None = None,
    skip_list: set[SkipListKey] | None = None,
):
    '''Create a function that iterates over paths in scan_directory using the given Solr URL.

    Files are matched to Solr documents by DICOM SOP Instance UID rather than by filesystem path,
    since LabCAS archive paths and local scan paths may differ. `collection_directory` identifies
    the collection in which those UIDs must exist.

    When `skip_list` is provided, Solr documents whose BlindedSiteID, eventID, name,
    dicom_StudyInstanceUID, and dicom_SeriesInstanceUID match a skip-list entry are omitted.
    '''
    _logger.info('🔍 Creating Solr paths iterator for %s with batch size %d', scan_directory, batch_size)
    if site_id_override:
        _logger.info('🔍 Using overridden site ID %s', site_id_override)
    skip_keys = skip_list or set()
    skipped_count = 0

    collection_name = os.path.basename(os.path.normpath(collection_directory))

    def _first_value(doc: dict, field: str, default: str) -> str:
        value = doc.get(field)
        if isinstance(value, list):
            value = value[0] if value else None
        return str(value) if value is not None else default

    def _collect_existing_paths(solr: pysolr.Solr, uids_to_paths: dict[str, list[str]]) -> set[PotentialFile]:
        nonlocal skipped_count
        if not uids_to_paths:
            return set()
        quoted_uids = ' OR '.join(f'"{uid}"' for uid in uids_to_paths)
        query = f'dicom_SOPInstanceUID:({quoted_uids})'
        results = solr.search(
            query,
            fq=f'CollectionId:"{collection_name}"',
            sort='id asc',
            rows=len(uids_to_paths),
            fl=[
                'dicom_SOPInstanceUID', 'eventID', 'BlindedSiteID', 'name',
                'dicom_StudyInstanceUID', 'dicom_SeriesInstanceUID',
            ],
        )
        existing_paths: set[PotentialFile] = set()
        for doc in results.docs:
            event_id = _first_value(doc, 'eventID', '«unknown event»')
            doc_site_id = _first_value(doc, 'BlindedSiteID', '«unknown site»')
            if skip_keys:
                skip_key = (
                    _first_value(doc, 'BlindedSiteID', '').strip(),
                    _first_value(doc, 'eventID', '').strip(),
                    _first_value(doc, 'name', '').strip(),
                    _first_value(doc, 'dicom_StudyInstanceUID', '').strip(),
                    _first_value(doc, 'dicom_SeriesInstanceUID', '').strip(),
                )
                if skip_key in skip_keys:
                    path_count = 0
                    doc_uids = doc.get('dicom_SOPInstanceUID', [])
                    if not isinstance(doc_uids, list):
                        doc_uids = [doc_uids]
                    for uid in (str(value) for value in doc_uids):
                        path_count += len(uids_to_paths.get(uid, []))
                    skipped_count += path_count
                    _logger.debug(
                        '🔍 Skipping %d path(s) matching skip-list entry %s', path_count, skip_key,
                    )
                    continue
            doc_uids = doc.get('dicom_SOPInstanceUID', [])
            if not isinstance(doc_uids, list):
                doc_uids = [doc_uids]
            for uid in (str(value) for value in doc_uids):
                for path in uids_to_paths.get(uid, []):
                    existing_paths.add(PotentialFile(
                        path,
                        site_id=site_id_override or doc_site_id,
                        event_id=event_id,
                        event_id_tag=event_id_tag,
                        extra_reporting_tags=extra_reporting_tags,
                    ))
        return existing_paths

    solr = pysolr.Solr(solr_url, verify=False)
    paths: set[PotentialFile] = set()
    batch: dict[str, list[str]] = {}

    # First pass to populate `paths` with files both in the filesystem and in Solr
    for path in iterate_paths(scan_directory):
        try:
            ds = pydicom.dcmread(path, stop_before_pixels=True, specific_tags=['SOPInstanceUID'])
            sop_instance_uid = str(getattr(ds, 'SOPInstanceUID', '')).strip('\x00').strip()
        except (IOError, pydicom.errors.InvalidDicomError) as ex:
            _logger.debug('⚠️ Skipping %s because its SOP Instance UID cannot be read: %s', path, ex)
            continue
        if not sop_instance_uid:
            _logger.debug('⚠️ Skipping %s because it has no SOP Instance UID', path)
            continue
        batch.setdefault(sop_instance_uid, []).append(path)
        if len(batch) >= batch_size:
            paths.update(_collect_existing_paths(solr, batch))
            batch.clear()

    # Pick up any remaining files in the last batch
    if batch: paths.update(_collect_existing_paths(solr, batch))

    if skip_keys:
        _logger.info(
            '🔍 Omitted %d path(s) via skip list; %d path(s) remain for validation',
            skipped_count, len(paths),
        )
    _logger.info('🔍 Found %d paths in both the filesystem at %s and in Solr %s', len(paths), scan_directory, solr_url)
    def _iterate() -> Iterable[PotentialFile]:
        for path in paths:
            yield path
    return _iterate


def main():
    '''Main entry point to get the show on the road.'''
    recognizer_help_lines = ['PHI/PII Recognizers:']
    for name, recognizer_class in PHI_PII_RECOGNIZERS.items():
        marker = ' (default)' if name == DEFAULT_PHI_PII_RECOGNIZER else ''
        recognizer_help_lines.append(f'• {name}{marker}: {recognizer_class.description}')
    
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='\n'.join(recognizer_help_lines),
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_standard_argparse_options(parser)
    parser.add_argument(
        '-s', '--score', type=_score_type, default=PHI_PII_THRESHOLD,
        help='Maximum PHI/PII score between 0.0 and 1.0, defaults to %(default)f; not all recognizers use a score, so this is optional'
    )
    parser.add_argument(
        '-c', '--concurrency', type=int, default=cpu_count(), help='Number of concurrent processes, defaults to %(default)d'
    )
    parser.add_argument(
        '-r', '--recognizer', choices=PHI_PII_RECOGNIZERS.keys(), default=DEFAULT_PHI_PII_RECOGNIZER,
        help='PHI/PII recognizer to use (see recognizer descriptions below)'
    )
    parser.add_argument(
        '-u', '--url', help='URL to LabCAS Solr (optional; if not provided, files will not be confirmed published)'
    )
    parser.add_argument(
        '-o', '--output', default='.',
        help='Output directory for CSV files (defaults to .); typically --output reports/Prostate_MRI etc.'
    )
    parser.add_argument(
        '-n', '--new-data', action='store_true', help='Scan for new data (subject to stricter checks; default False)'
    )
    parser.add_argument(
        '--skip-dicom-validation', action='store_true',
        help='Skip profile-based DICOM tag validation (PHI/PII detection still runs unless --recognizer accepting)'
    )
    parser.add_argument(
        '--list-profiles',
        action='store_true',
        help='Print all known validation profiles and exit (no scan)',
    )
    parser.add_argument(
        '--subset',
        help='Optional site subdirectory under directory to scan (example: Images_Site_uDUsCV9ikmtw)',
    )
    parser.add_argument(
        '--site-id',
        help='Override the blinded site ID (defaults to the value inferred from filesystem paths or Solr)',
    )
    parser.add_argument(
        '--replace-event-id-column', type=_tag_spec_type, metavar='TAG',
        help=(
            'Replace the Event ID column with the value of a DICOM tag instead of the event ID '
            'inferred from the file path (or from Solr); TAG may be a keyword such as PatientID or a '
            '(group,element) hex ID such as 0010,0020 or (0010,0020). Useful for collections that lack '
            'event IDs, or to override the event ID—for example, with patient IDs—in collections that do'
        ),
    )
    parser.add_argument(
        '--extra-reporting-column', action='append', type=_tag_spec_type, metavar='TAG',
        dest='extra_reporting_columns', default=None,
        help=(
            'Append a right-side CSV column with the value of a DICOM tag for each finding row; '
            'repeat for multiple columns (order preserved; duplicates kept once). TAG may be a '
            'keyword such as CTDIvol or a (group,element) hex ID such as 0018,9345'
        ),
    )
    parser.add_argument(
        '--skip-list', metavar='FILE',
        help=(
            'CSV of reviewed exceptions to omit from Solr-backed validation; requires --url. '
            'Matches Site ID, Event ID, basename of File Path, Study Instance UID, and '
            'Series Instance UID to Solr BlindedSiteID, eventID, name, dicom_StudyInstanceUID, '
            'and dicom_SeriesInstanceUID'
        ),
    )
    parser.add_argument('directory', nargs='?', help='Directory to scan for DICOM files')
    args = parser.parse_args()
    _configure_logging(args.loglevel, args.log_file)
    if args.list_profiles:
        for name in sorted(PROFILES.keys(), key=lambda n: n.name):
            print(PROFILES[name], end='\n\n')
        sys.exit(0)
    _logger.info('🧵 Multiprocessing start method: %s', get_context().get_start_method())
    # Surface OCR availability up front: the simple-scoring recognizer relies on Tesseract for
    # burned-in (pixel) PHI/PII detection, and a missing or too-old engine silently yields no findings.
    if args.recognizer == 'simple-scoring':
        check_ocr_availability()
    output_directory = args.output.strip()
    os.makedirs(output_directory, exist_ok=True)
    if not args.directory:
        _logger.error('💥 No directory provided')
        sys.exit(1)

    if args.skip_list and not args.url:
        _logger.error('💥 --skip-list requires --url')
        sys.exit(1)

    skip_list: set[SkipListKey] | None = None
    if args.skip_list:
        try:
            skip_list = _load_skip_list(args.skip_list)
        except ValueError as ex:
            _logger.error('💥 %s', ex)
            sys.exit(1)

    collection_directory = args.directory
    scan_directory = collection_directory
    if args.subset:
        subset = args.subset.strip()
        if not subset:
            _logger.error('💥 --subset cannot be empty')
            sys.exit(1)
        scan_directory = os.path.join(collection_directory, subset)

    site_id_override = args.site_id.strip() if args.site_id else None
    if args.site_id is not None and not site_id_override:
        _logger.error('💥 --site-id cannot be empty')
        sys.exit(1)

    event_id_column_name = (
        _tag_display_name(args.replace_event_id_column) if args.replace_event_id_column else 'Event ID'
    )
    extra_reporting_tags = _dedupe_tags(args.extra_reporting_columns)
    extra_reporting_column_names = [_tag_display_name(tag) for tag in extra_reporting_tags]
    if extra_reporting_column_names:
        _logger.info('🔍 Extra reporting columns: %s', ', '.join(extra_reporting_column_names))

    if args.url:
        solr_url = args.url.strip()
        solr_url = solr_url if solr_url.endswith('/') else solr_url + '/'
        if 'files' not in solr_url:
            solr_url += 'files/'
        _logger.info('🔍 Solr URL is %s', solr_url)
        file_generator = _create_solr_paths_iterator(
            solr_url, scan_directory, collection_directory, site_id_override=site_id_override,
            event_id_tag=args.replace_event_id_column,
            extra_reporting_tags=extra_reporting_tags,
            skip_list=skip_list,
        )
    else:
        _logger.info('🔍 Not using Solr (no URL provided)')
        solr_url = None
        file_generator = _create_non_solr_paths_iterator(
            scan_directory, site_id=site_id_override, event_id_tag=args.replace_event_id_column,
            extra_reporting_tags=extra_reporting_tags,
        )

    db_path = None
    check_directory(scan_directory)
    _logger.info('🔍 Scanning directory: %s', scan_directory)
    if args.subset:
        _logger.info('🔍 Subset filter active: %s', args.subset.strip())
    try:
        with logging_redirect_tqdm():
            if args.concurrency == 1:
                findings = validate_single(args.recognizer, args, file_generator, args.new_data)
                _logger.info('🔍 Found %d findings', len(findings))
                report = Report(
                    findings=findings, score=args.score, event_id_column_name=event_id_column_name,
                    extra_reporting_column_names=extra_reporting_column_names,
                )
            else:
                db_path, total_findings = validate_pool(
                    args.recognizer, args, args.concurrency, file_generator, args.new_data
                )
                _logger.info('🔍 Found %d findings', total_findings)
                report = Report(
                    db_path=db_path, score=args.score, event_id_column_name=event_id_column_name,
                    extra_reporting_column_names=extra_reporting_column_names,
                )
                _logger.debug('🔍 Wrote database in: %s', db_path)
        report.generate_report(output_directory, for_new_data=args.new_data)
    finally:
        if db_path:
            try:
                os.remove(db_path)
            except OSError as ex:
                _logger.warning('⚠️ Could not remove temporary findings database %s: %s', db_path, ex)
        
    sys.exit(0)

if __name__ == '__main__':
    main()
