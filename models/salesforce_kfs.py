import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from pydantic import TypeAdapter, ValidationError

from models.kfs_schema import Amount, money_input
from services.errors import DocumentError
from settings import MAX_KFS_ROWS


from models.salesforce_common import invalid, get, scalar, fields, joined, items

KFS = {
    "borrower_name": "borrowerDetails.applicantName",
    "borrower_address": "borrowerDetails.residentialAddress.fullAddress",
    "borrower_constitution": "borrowerDetails.accountRecordType",
    "otp_consent_datetime": "customerAcceptance.otpConsentDateTime",
    "consent_ip_address": "customerAcceptance.ipAddress",
    "consent_mobile_number": "customerAcceptance.mobileNumber",
    "date_of_kfs": "metadata.generatedDate",
    "webtop_no": "metadata.webtopId",
    "sanctioned_loan_amount": "loanDetails.loanAmount",
    "interest_rate": "loanDetails.interestRate",
    "epi_amount": "loanDetails.emiAmount",
    "annual_percentage_rate": "loanDetails.annualPercentageRate",
    "schedule_as_of_date": "repaymentSchedule.scheduleAsOfDate",
    "number_of_epis": "repaymentSchedule.totalInstallments",
    "processing_fee": "feeAndCharges.processingFee.amountExcludingGST",
    "documentation_charges": "feeAndCharges.documentCharges.amountExcludingGST",
    "cpp_charges": "feeAndCharges.cppInsurance.amountExcludingGST",
    "hdfc_life_insurance": "feeAndCharges.hdfcInsurance.amountExcludingGST",
    "tata_aig_insurance": "feeAndCharges.aigInsurance.amountExcludingGST",
    "stamp_duty": "feeAndCharges.stampCharges.amount",
    "total_fees_payable": "feeAndCharges.feeChargesPayable",
    "fees_payable_to_tcl": "feeAndCharges.payableToTCL",
    "fees_payable_to_third_party": "feeAndCharges.payableToThirdPartyToTCL",
    "total_gst": "feeAndCharges.feeChargesGST",
    "net_disbursed_amount": "loanDetails.netDisbursementAmount",
    "total_interest_amount": "loanDetails.totalInterest",
    "total_amount_to_be_paid": "loanDetails.totalRepaymentAmount",
    "broken_period_interest": "loanDetails.brokenPeriodInterest",
}
ROW = {
    "installment_no": "installmentNumber",
    "date": "dueDate",
    "outstanding_principal": "openingPrincipal",
    "principal": "principalAmount",
    "interest": "interestAmount",
    "total": "installmentAmount",
}


def amount(value):
    try:
        return money_input(value)
    except ValueError:
        raise DocumentError(
            "INVALID_FINANCIAL_DATA", "Invalid Salesforce amount."
        ) from None


def to_date(value):
    """Preserve the calendar day supplied by Salesforce, including for offsets."""
    if not isinstance(value, str):
        return value
    try:
        if re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", value):
            day = datetime.strptime(value, "%d/%m/%Y")
        elif re.fullmatch(r"[0-9]{2}-[0-9]{2}-[0-9]{4}", value):
            day = datetime.strptime(value, "%d-%m-%Y")
        elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            day = datetime.strptime(value, "%Y-%m-%d")
        elif re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
            value,
        ):
            day = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            return value
    except ValueError:
        return value
    return f"{day.day:02}/{day.month:02}/{day.year:04}"


def clean_text(value):
    if not isinstance(value, str):
        return value
    return " ".join(re.sub(r"<\s*br\s*/?\s*>", " ", value, flags=re.IGNORECASE).split())


FEE_ITEMS = (
    "processingFee",
    "documentCharges",
    "hdfcInsurance",
    "aigInsurance",
    "cppInsurance",
)
PAISE = Decimal("0.01")
CURRENCY = TypeAdapter(Amount)


def fee_amount(value):
    try:
        return CURRENCY.validate_python(amount(value))
    except ValidationError:
        raise DocumentError(
            "INVALID_FINANCIAL_DATA", "Invalid Salesforce amount."
        ) from None


def additional_fee_disclosures(body, data):
    fees = get(body, "feeAndCharges")
    gross = scalar(fees, "additionalProcessingFee.grossAmount")
    net = scalar(fees, "additionalProcessingFee.amountExcludingGST")
    for key, item in (fees or {}).items():
        if key in (*FEE_ITEMS, "additionalProcessingFee") or not isinstance(item, dict):
            continue
        if any(
            item.get(field) is not None and amount(item[field]) != 0
            for field in ("grossAmount", "amountExcludingGST")
        ):
            raise DocumentError("UNMAPPED_DISCLOSURE", "Unmapped itemized fee.")
    if all(v is None or amount(v) == 0 for v in (gross, net)):
        return
    if gross is None or net is None:
        invalid("Supply both gross and tax-exclusive additional processing fees.")
    gross = fee_amount(gross)
    raw_net = amount(net)
    if not raw_net or gross * raw_net < 0:
        invalid("Inconsistent additional processing fee amounts.")
    printed_net = fee_amount(raw_net.quantize(PAISE, rounding=ROUND_HALF_UP))
    if not printed_net:
        invalid("Additional processing fee is below display precision.")
    rate = scalar(fees, "gstRate")
    if rate is not None:
        rate = amount(rate)
        if (
            abs(rate) > 100
            or (raw_net * (1 + rate / 100)).quantize(PAISE, rounding=ROUND_HALF_UP)
            != gross
        ):
            invalid(
                "Additional processing fee differs from its gross amount and GST rate."
            )
    elif abs(gross) < abs(raw_net):
        invalid("Inconsistent additional processing fee amounts.")
    data["other_charges"] = printed_net
    data["additional_processing_fee_label"] = "Addl. processing fee"
    known_tax = gross - printed_net
    supplied_tax = data.get("total_gst")
    for item in FEE_ITEMS:
        item_net = scalar(fees, item + ".amountExcludingGST")
        item_gross = scalar(fees, item + ".grossAmount")
        if item_gross is None:
            if item_net is not None and amount(item_net) != 0 and supplied_tax is None:
                invalid("Supply total GST or gross and net itemized fees.")
            continue
        net_amount = fee_amount(item_net)
        gross_amount = fee_amount(item_gross)
        if (
            gross_amount * net_amount < 0
            or (rate is None or rate >= 0) and abs(gross_amount) < abs(net_amount)
        ):
            invalid("Inconsistent gross and tax-exclusive fees.")
        known_tax += gross_amount - net_amount
    if supplied_tax is None:
        data["total_gst"] = known_tax
    elif known_tax >= 0 and 0 <= fee_amount(supplied_tax) < known_tax:
        invalid("Total GST is below the itemized fee taxes.")


def malayalam_address(text, address):
    """Repair a duplicated Salesforce address prefix only when its parts agree."""
    if not isinstance(text, str):
        return text
    first, second, landmark = (
        clean_text(address.get(key))
        for key in ("addressLine1", "addressLine2", "landmark")
    )
    if not all(isinstance(part, str) and part for part in (first, second, landmark)):
        return text
    if first.casefold() != second.casefold():
        return text
    line = re.escape(first)
    prefix = rf"^({line})(?:[ ,]+{line})+[ ,]*(?={re.escape(landmark)}(?:[ ,]|$))"
    return re.sub(prefix, r"\1, ", text, count=1, flags=re.IGNORECASE)


def co_borrower_disclosures(body, language):
    parties = []
    party_keys = (
        "coApplicantDetails",
        "coBorrowerDetails",
        "coApplicants",
        "coBorrowers",
    )
    for key in party_keys:
        supplied = body.get(key)
        if supplied is None:
            continue
        candidates = supplied if isinstance(supplied, list) else [supplied]
        for person in candidates:
            if not isinstance(person, dict):
                invalid("Expected a co-borrower object.")
            address = scalar(person, "residentialAddress.fullAddress")
            if not address:
                address = joined(
                    get(person, "residentialAddress"),
                    "addressLine1 addressLine2 locality landmark city state pincode",
                    ", ",
                )
            address = clean_text(address)
            if language == "malayalam" and address:
                address = malayalam_address(address, get(person, "residentialAddress"))
            values = {
                "coborrower_name": scalar(person, "accountName")
                or scalar(person, "applicantName"),
                "coborrower_constitution": scalar(person, "accountRecordType"),
                "coborrower_address": address,
            }
            if any(v is not None and str(v).strip() for v in values.values()):
                parties.append(values)
            elif person.get("accountId") or person.get("applicantId"):
                invalid("Co-borrower details are missing for the supplied co-borrower.")
    if len(parties) > 1:
        invalid("The KFS template has room for one co-borrower.")
    if parties:
        return parties[0]
    if any(key in body for key in party_keys):
        return {
            "coborrower_name": None,
            "coborrower_constitution": None,
            "coborrower_address": None,
        }
    return {}


def kfs(body, trace_id, language):
    for path, expected in (
        ("metadata.currency", "INR"),
        ("metadata.curr", "INR"),
        ("repaymentSchedule.curr", "INR"),
        ("repaymentSchedule.currency", "INR"),
        ("loanDetails.repaymentFrequency", "Monthly"),
        ("loanDetails.interestRateType", "Fixed"),
    ):
        supplied = scalar(body, path)
        if supplied is not None and (
            not isinstance(supplied, str) or supplied.casefold() != expected.casefold()
        ):
            invalid("The supplied product terms differ from the printed KFS terms.")
    due_day = scalar(body, "loanDetails.repaymentDueDay")
    if due_day is not None and (type(due_day) is not int or due_day != 4):
        invalid("Repayment due day differs from the printed KFS cycle.")
    additional_apr = scalar(body, "aprCalculation.additionalAnnualPercentageRate")
    if additional_apr is not None and amount(additional_apr) != 0:
        raise DocumentError(
            "UNMAPPED_DISCLOSURE",
            "The KFS mapping has no separate field for the additional fee or APR.",
        )
    for fee in FEE_ITEMS:
        obj = get(body, "feeAndCharges." + fee)
        if (
            scalar(obj, "grossAmount") is not None
            and scalar(obj, "amountExcludingGST") is None
        ):
            invalid("Supply the tax-exclusive fee for the printed KFS.")
    data = fields(body, KFS)
    data.update(co_borrower_disclosures(body, language))
    for field, key in (
        ("consent_ip_address", "ipAddress"),
        ("consent_mobile_number", "mobileNumber"),
    ):
        if not data.get(field):
            value = scalar(body, "borrowerDetails." + key)
            if value is not None:
                data[field] = value
    additional_fee_disclosures(body, data)
    account_name = scalar(body, "borrowerDetails.accountName")
    if account_name is not None and (
        not isinstance(account_name, str) or account_name.strip()
    ):
        data["borrower_name"] = account_name
    if "borrower_address" in data:
        data["borrower_address"] = clean_text(data["borrower_address"])
        if language == "malayalam":
            data["borrower_address"] = malayalam_address(
                data["borrower_address"],
                get(body, "borrowerDetails.residentialAddress"),
            )
    if not data.get("borrower_address"):
        address = joined(
            get(body, "borrowerDetails.residentialAddress"),
            "addressLine1 addressLine2 locality city state pincode",
            ", ",
        )
        if address:
            data["borrower_address"] = clean_text(address)
    for key, path in (
        ("sanctioned_loan_amount", "applicationDetails.approvedLoanAmount"),
        ("annual_percentage_rate", "aprCalculation.annualPercentageRate"),
        ("webtop_no", "applicationDetails.webtopId"),
        ("broken_period_interest", "feeAndCharges.bpiCharges"),
        ("net_disbursed_amount", "feeAndCharges.netDisbursementAmount"),
    ):
        if key not in data and (value := scalar(body, path)) is not None:
            data[key] = value
        elif (
            key in data
            and (value := scalar(body, path)) is not None
            and key != "webtop_no"
        ):
            if amount(value) != amount(data[key]):
                invalid("Conflicting Salesforce amounts for the same KFS disclosure.")
    months = scalar(body, "loanDetails.loanTenureMonths")
    if months is not None:
        if type(months) is not int or months < 1:
            invalid("Expected a positive whole number of loan tenure months.")
        data["loan_term"] = f"{months} months"
    # Preserve explicit null disclosures separately from omitted required keys.
    for key in ("borrower_name", "sanctioned_loan_amount", "schedule_as_of_date"):
        parent, leaf = KFS[key].split(".")
        section = get(body, parent)
        if isinstance(section, dict) and leaf in section:
            data.setdefault(key, scalar(section, leaf))
    for key in ("date_of_kfs", "schedule_as_of_date"):
        if key in data:
            data[key] = to_date(data[key])
    rows = [
        {target: scalar(row, source) for target, source in ROW.items() if source in row}
        for row in items(body, "repaymentSchedule.installments", MAX_KFS_ROWS)
    ]
    if not rows or any(row.keys() != ROW.keys() for row in rows):
        raise DocumentError(
            "INVALID_REPAYMENT_SCHEDULE",
            "Supply all six instalment keys; pending cell values may be null.",
        )
    for row in rows:
        row["date"] = to_date(row["date"])
    for total_key, row_key in (
        ("totalPrincipal", "principal"),
        ("totalInterest", "interest"),
        ("totalRepayment", "total"),
    ):
        supplied = scalar(body, "repaymentSchedule." + total_key)
        if supplied is None:
            continue
        declared = amount(supplied)
        if all(row[row_key] is not None for row in rows) and declared != sum(
            amount(row[row_key]) for row in rows
        ):
            raise DocumentError(
                "INVALID_REPAYMENT_SCHEDULE",
                "Schedule summary differs from its instalment rows.",
            )
    return {
        "requestId": body.get("requestId", trace_id),
        "recordId": scalar(body, "applicationDetails.opportunityId")
        or scalar(body, "metadata.loanApplicationId"),
        "number_of_installments": scalar(body, "repaymentSchedule.totalInstallments"),
        "data": data,
        "repaymentSchedule": rows,
    }
