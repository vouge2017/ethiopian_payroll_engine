"""
Multilingual Language Strings — Core UI Translation

Supports: English (en), Amharic (am), Afaan Oromoo (om)

Usage in templates:
    {{ _('dashboard') }}  → 'ዳሽቦርድ' (Amharic) or 'Dashboard' (English) or 'Daashboordii' (Afaan Oromoo)
"""

from payroll_engine.i18n_first_use import FIRST_USE_COPY
from payroll_engine.i18n_om import STRINGS_OM

# Exact English renderings for strings whose title-cased key form would not
# match the required user-facing wording. Amharic/Oromo live in STRINGS /
# STRINGS_OM; English falls back to key.replace('_', ' ').title().
ENGLISH_OVERRIDES = {
    'confirm_with_tax_centre': 'Confirm with your tax centre.',
    'deadline_set_by_company': 'set by your company',
}

# Amharic strings — 164 keys
STRINGS = {
    # Navigation & Actions
    'dashboard': 'ዳሽቦርድ',
    'employees': 'ሰራተኞች',
    'run_payroll': 'ደመወዝ አዘጋጅ',
    'payroll': 'የተሰሩ ደመወዞች',
    'payroll_runs': 'የተሰሩ ደመወዞች',
    'reports': 'ሪፖርቶች',
    'team': 'የቡድን አባላት',
    'my_dashboard': 'የእኔ ዳሽቦርድ',
    'my_payslips': 'የእኔ የደመወዝ ወረቀቶች',
    'my_profile': 'የእኔ መገለጫ',
    'logout': 'ውጣ',
    'help': 'እርዳታ',
    'log_in': 'ግባ',
    'register': 'ተመዝገብ',
    'add_employee': 'ሰራተኛ መዝግብ',
    'save_employee': 'ሰራተኛ አስቀምጥ',
    'cancel': 'ሰርዝ',
    'search': 'ፈልግ',
    'upload_csv': 'CSV ጭን',
    'select_csv': 'የCSV ፋይል ምረጥ',
    'view_all': 'ሁሉንም እይ',
    'download': 'አውርድ',
    'add': 'መዝግብ',
    'confirm_approve': 'አረጋግጥና አጽድቅ',
    'reactivate': 'መልሰህ አንቃ',
    'link': 'አያይዝ',
    'terminate_employee': 'ሰራተኛ አሰናብት',
    'oromoo': 'ኦሮሞኛ',
    'actions': 'ተግባራት',
    'show_calculation': 'ስሌት አሳይ',
    'entries': 'ምዝገባዎች',
    'overtime': 'ትርፍ ሰዓት',
    # Employee Fields
    'employee_id': 'የሰራተኛ መታወቂያ',
    'full_name': 'ሙሉ ስም',
    'name': 'ስም',
    'phone': 'ስልክ',
    'department': 'ክፍል',
    'position': 'የስራ መደብ',
    'start_date': 'የስራ መጀመሪያ ቀን',
    'basic_salary': 'መሠረታዊ ደመወዝ',
    'allowances': 'አበል',
    'gross_salary': 'ጠቅላላ ደመወዝ',
    'bank_account': 'የባንክ ሂሳብ',
    'payment_method': 'የክፍያ መንገድ',
    'tin': 'TIN',
    'role': 'ድርሻ',
    'joined': 'የተቀጠረበት ቀን',
    'status': 'ሁኔታ',
    'deactivated': 'የታገደ',
    'linked_user': 'የተያያዘ ተጠቃሚ',
    # Payroll
    'payroll_summary': 'የደመወዝ ማጠቃለያ',
    'payroll_history': 'የደመወዝ ታሪክ',
    'period': 'ወቅት',
    'date': 'ቀን',
    'earnings': 'ገቢዎች',
    'deductions': 'ተቀናሾች',
    'gross': 'ጠቅላላ ገቢ',
    'income_tax': 'የስራ ግብር',
    'employee_pension': 'የሰራተኛ ጡረታ',
    'employer_pension': 'የድርጅት ጡረታ',
    'total_deductions': 'ጠቅላላ ተቀናሽ',
    'net_pay': 'የተጣራ ክፍያ',
    'net': 'የተጣራ',
    'payment': 'ክፍያ',
    'pdf': 'PDF',
    'payslips': 'የደመወዝ ወረቀቶች',
    'payslip_history': 'የደመወዝ ወረቀቶች ታሪክ',
    'no_payslips': 'እስካሁን ምንም የደመወዝ ወረቀት የለም',
    'no_runs': 'እስካሁን የተሰራ ደመወዝ የለም',
    'recent_payroll_runs': 'በቅርቡ የተሰሩ ደመወዞች',
    'recent_payslips': 'የቅርብ የደመወዝ ወረቀቶች',
    'recent_runs': 'የቅርብ ስራዎች',
    'confirm_payroll_processing': 'የደመወዝ ዝግጅቱን ያረጋግጡ',
    'enter_password_confirm': 'ለማረጋገጥ የይለፍ ቃልዎን ያስገቡ',
    'your_login_password': 'የመግቢያ ይለፍ ቃልዎ',
    'total_employees': 'ጠቅላላ ሰራተኞች',
    'total_gross': 'ጠቅላላ ጥቅል ደመወዝ',
    'total_tax': 'ጠቅላላ ግብር',
    'total_net': 'ጠቅላላ የተጣራ ክፍያ',
    # Overtime
    'overtime_this_month': 'የዚህ ወር ትርፍ ሰዓት',
    'total_hours': 'ጠቅላላ ሰዓት',
    'over_limit': 'ከገደብ በላይ',
    'hours': 'ሰዓታት',
    'type': 'ዓይነት',
    'rate': 'ተመን',
    # Compliance & Reports
    'compliance': 'ህግ ማክበር',
    'compliance_score': 'የህግ ማክበር ደረጃ',
    'compliance_details': 'የህግ ማክበር ዝርዝሮች',
    'erca_filing': 'ERCA Filing',
    'tax_filing_deadline': 'የግብር ማስታወቂያ የመጨረሻ ቀን',
    'pension_deadline': 'የጡረታ ክፍያ የመጨረሻ ቀን',
    'pension_contribution_deadline': 'የጡረታ መዋጮ የመጨረሻ ቀን',
    'pssa_remittance': 'PSSSA Remittance',
    'reports_compliance': 'ሪፖርቶችና ህግ ማክበር',
    'total_checks': 'ጠቅላላ ፍተሻዎች',
    'issue': 'ችግር',
    'override': 'ተሻገር',
    'reason': 'ምክንያት',
    'note': 'ማስታወሻ',
    'why_ok': 'ይህ ለምን ተፈቀደ?',
    # Dashboard
    'latest_net_pay': 'የቅርብ የተጣራ ክፍያ',
    'last_payroll_run': 'መጨረሻ የተሰራ ደመወዝ',
    'quick_actions': 'ፈጣን ተግባራት',
    # Termination
    'severance_preview': 'የስንብት ክፍያ ስሌት ቅድመ-እይታ',
    'termination_reason': 'የስንብት ምክንያት',
    'last_working_day': 'የመጨረሻ የስራ ቀን',
    'years_of_service': 'የአገልግሎት ዘመን',
    # Team & Linking
    'current_members': 'የአሁኑ አባላት',
    'add_team_member': 'የቡድን አባል መዝግብ',
    'phone_or_email': 'ስልክ ወይም ኢሜይል',
    'user_account': 'የተጠቃሚ መለያ',
    'link_employee_user': 'ሰራተኛውን ከተጠቃሚ መለያ ጋር አያይዝ',
    # Login & Registration
    'password': 'የይለፍ ቃል',
    'forgot_password': 'የይለፍ ቃል ረስተዋል?',
    'remember_me': 'አስታውሰኝ',
    'email': 'ኢሜይል',
    'yes': 'አዎ',
    'no': 'አይደለም',
    # CSV & Format
    'csv_format': 'የCSV ቅርፅ',
    'bank_telebirr': 'ባንክ / ቴሌብር',
    # Flash Messages
    'how_tax_calculated': 'ግብር እንዴት ይሰላል?',
    # DRAFT TRANSLATION (RC-38000-01), pending native-speaker review:
    # PAYE is on gross taxable pay before the 7% pension (Proc. 979/2016); RC-38000-01 closed.
    'tax_explainer_intro': 'የኢትዮጵያ የገቢ ግብር ደረጃ በደረጃ የሚጨምሩ መጣኔዎችን ይጠቀማል (አዋጅ ቁጥር 1395/2025)። የገቢ ግብር የሚሰላው 7% የሠራተኛ ጡረታ መዋጮ ከመቀነሱ በፊት ባለው ጠቅላላ ግብር የሚከፈልበት ገቢ ላይ ነው (አዋጅ ቁጥር 979/2016፣ በአዋጅ ቁጥር 1395/2025 የተሻሻለ፣ RC-38000-01)።',
    'bracket': 'ደረጃ',
    'taxable_range': 'ግብር የሚከፈልበት ገቢ ክልል',
    'tax_rate': 'መጠን',
    'personal_relief': 'የግል የግብር ቅናሽ',
    'per_month': 'በወር',
    # DRAFT TRANSLATION (RC-38000-01), pending native-speaker review.
    'pension_before_tax': 'የገቢ ግብር የሚሰላው 7% የሠራተኛ ጡረታ መዋጮ ከመቀነሱ በፊት ባለው ጠቅላላ ግብር የሚከፈልበት ገቢ ላይ ነው (አዋጅ ቁጥር 979/2016፣ በአዋጅ ቁጥር 1395/2025 የተሻሻለ፣ RC-38000-01)።',
    'of_basic_salary': 'የመነሻ ደመወዝ',
    'then_tax': 'ከዚያ ግብር ይሰላል',
    # Pay-item settings (catalog PR 2). DRAFT TRANSLATION, pending native-speaker review.
    'pay_items': 'የክፍያ ዓይነቶች',
    'employer_contributions': 'የአሠሪ መዋጮዎች',
    'tax': 'ግብር',
    'deactivate': 'አግድ',
    'delete': 'አጥፋ',
    'save_changes': 'ለውጦችን አስቀምጥ',
    'edit_names': 'ስም አስተካክል',
    'locked': 'የተቆለፈ',
    'inactive': 'ሥራ ላይ ያልሆነ',
    'add_pay_item': 'የክፍያ ዓይነት ጨምር',
    'move_up': 'ወደ ላይ',
    'move_down': 'ወደ ታች',
    'in_use': 'በጥቅም ላይ ያለ',
    'item_code': 'ኮድ',
    # Catalog PR 3. DRAFT TRANSLATION, pending native-speaker review.
    'tax_and_legal': 'ግብርና የሕግ መለያዎች',
    'item_kind': 'ዓይነት',
    'english_name': 'ስም (እንግሊዝኛ)',
    'amharic_name': 'ስም (አማርኛ)',
    'oromo_name': 'ስም (ኦሮምኛ)',
    # Catalog PR 4b (version history). DRAFT TRANSLATION, pending native-speaker review.
    'version': 'ስሪት',
    'version_history': 'የለውጥ ታሪክ',
    'effective_from': 'ተፈጻሚ ከሚሆንበት ቀን',
    'changed_by': 'የቀየረው',
    'recorded_at': 'የተመዘገበበት ጊዜ',
    'what_changed': 'የተቀየረው',
    'current_version': 'የአሁኑ ስሪት',
    'first_version': 'የመጀመሪያ ስሪት',
    # Catalog PR 5 (employee assignments). DRAFT TRANSLATION, pending native-speaker review.
    'assigned_pay_items': 'የተመደቡ የክፍያ ዓይነቶች',
    'import_pay_items': 'የክፍያ ዓይነቶችን ከፋይል አስገባ',
    'pay_item': 'የክፍያ ዓይነት',
    'amount': 'መጠን',
    'ends_on': 'የሚያበቃበት ቀን',
    'edit': 'አስተካክል',
    'end_assignment': 'አቋርጥ',
    'amount_type': 'የመጠን ዓይነት',
    'label': 'መግለጫ',
    'assign': 'መድብ',
    'deduction': 'ተቀናሽ',
    'change_from': 'ለውጡ የሚጀምርበት ቀን',
    'dry_run_preview': 'ቅድመ እይታ (ምንም አይቀመጥም)',
    'default_amount': 'መደበኛ መጠን',
    'starts_on': 'የሚጀምርበት ቀን',
    'own_amount': 'የሠራተኛው የራሱ መጠን',
    # Filing deadline note (Issue #133)
    'confirm_with_tax_centre': 'የግብር ምክንያቱን ከመረቃቸው ጋር ያረጋግጡ።',
    'deadline_set_by_company': 'በመሪያዎ የተመዘገበው።',
    # Issue #132 missing TIN. DRAFT TRANSLATION, pending native-speaker review.
    'missing_tin_warning_title': 'TIN ይጎድላል',
    'missing_tin_warning_body': 'eTax እና የገቢዎች ሚኒስቴር ለእያንዳንዱ ሠራተኛ ረድፍ TIN ይፈልጋሉ። ያለሱ የታክስ ሪፖርቱ በትክክል ሊዘጋጅ አይችልም፤ የጎደለው TIN ሊዘገብ ይችላል።',
    'missing_tin_warning_default': 'ነባሪው እርምጃ ተመልሶ TINዎቹን ማከል ነው።',
    'missing_tin_confirm_label': 'ከላይ የተዘረዘሩትን ሠራተኞች ያለ TIN ለመቀጠል ተረድቼ እቀበላለሁ።',
    'missing_tin_confirm_required': 'ያለ TIN ለመቀጠል ይህን ሳጥን ይምረጡ፤ ወይም ተመልሰው TIN ያክሉ።',
    'missing_tin_go_back': 'ተመልሼ TIN አክላለሁ',
    'missing_tin_approve_anyway': 'ያለ TIN ቀጥል',
    'missing_tin_export_warning_title': 'በዚህ የታክስ ሪፖርት ውስጥ TIN ይጎድላል',
    'missing_tin_export_warning_body': 'eTax እና የገቢዎች ሚኒስቴር ለእያንዳንዱ ሠራተኛ ረድፍ TIN ይፈልጋሉ። TIN የሌላቸው ረድፎች በeTax አይሳኩም። ሆኖም ማውጣቱ አሁንም ይቻላል።',
    'missing_tin_export_continue': 'ወደ ማውረድ ይቀጥሉ',
}

# English copy for keys that are not simple title-case words. Kept separate so
# the existing Amharic STRINGS map remains the source of available keys.
STRINGS_EN = {
    'missing_tin_warning_title': 'Missing TIN',
    'missing_tin_warning_body': (
        'eTax and the Ministry of Revenues require a TIN for every employee row. Without it the tax '
        'report cannot be prepared correctly, and the missing TIN may be reported.'
    ),
    'missing_tin_warning_default': 'The default action is to go back and add the TINs.',
    'missing_tin_confirm_label': 'I accept proceeding without a TIN for the employees listed above.',
    'missing_tin_confirm_required': 'Tick this box to continue without TINs, or go back and add them.',
    'missing_tin_go_back': 'Go back and add TINs',
    'missing_tin_approve_anyway': 'Continue without TINs',
    'missing_tin_export_warning_title': 'Missing TIN in this tax report',
    'missing_tin_export_warning_body': (
        'eTax and the Ministry of Revenues require a TIN for every employee row. Rows without a TIN '
        'will not pass eTax. The export is still available.'
    ),
    'missing_tin_export_continue': 'Continue to download',
}


STRINGS.update({key: copy[1] for key, copy in FIRST_USE_COPY.items()})


def get_string(key: str, language: str = 'en') -> str:
    """
    Get a translated string.

    Args:
        key: String key
        language: 'en' for English, 'am' for Amharic, 'om' for Afaan Oromoo

    Returns:
        Translated string, or key itself if not found
    """
    if key in FIRST_USE_COPY:
        return FIRST_USE_COPY[key][1 if language == 'am' else 0]
    if language == 'en' and key in ENGLISH_OVERRIDES:
        return ENGLISH_OVERRIDES[key]
    if language == 'am':
        return STRINGS.get(key, key)
    if language == 'om':
        return STRINGS_OM.get(key, key)
    if key in STRINGS_EN:
        return STRINGS_EN[key]
    return key.replace('_', ' ').title()


def get_all_strings(language: str = 'en') -> dict:
    """Get all strings for a language."""
    if language == 'am':
        return STRINGS.copy()
    if language == 'om':
        return {**{key: copy[0] for key, copy in FIRST_USE_COPY.items()}, **STRINGS_OM}
    return {key: get_string(key, 'en') for key in STRINGS}
