"""Translate Salesforce document envelopes into the existing validated request models."""

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pydantic import TypeAdapter, ValidationError
import re

from models.kfs_schema import Amount, money_input
from services.errors import DocumentError
from settings import MAX_KFS_ROWS


def invalid(message):
    raise DocumentError("INVALID_REQUEST", message)


def get(obj, path):
    for key in path.split("."):
        if obj is None:
            return None
        if not isinstance(obj, dict):
            invalid("Expected an object in the Salesforce payload.")
        obj = obj.get(key)
    return obj


def scalar(obj, path):
    value = get(obj, path)
    if isinstance(value, (dict, list)):
        invalid("Expected a scalar Salesforce field.")
    return value


def fields(obj, mapping):
    return {
        key: value
        for key, path in mapping.items()
        if (value := scalar(obj, path)) is not None
    }


def joined(obj, keys, separator):
    values = [scalar(obj, k) for k in keys.split()]
    if any(v is not None and not isinstance(v, str) for v in values):
        invalid("Expected text in a Salesforce name or address.")
    return separator.join(v.strip() for v in values if v and v.strip()) or None


def items(obj, path, limit):
    values = get(obj, path)
    if values is None:
        return []
    if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
        invalid("Expected a Salesforce array of objects.")
    if len(values) > limit:
        invalid("The Salesforce array exceeds the document capacity.")
    return values


APPLICATION = {
    "case_id": "application.caseId",
    "contract_number": "application.contractNumber",
    "rc_number": "application.rcNumber",
    "loan_purpose_other": "application.otherLoanPurpose",
    "salutation": "applicant.salutation",
    "date_of_birth": "applicant.dateOfBirth",
    "gender": "applicant.gender",
    "marital_status": "applicant.maritalStatus",
    "mothers_maiden_name": "applicant.mothersMaidenName",
    "mobile_number": "applicant.mobileNumber",
    "email": "applicant.emailAddress",
    "pan_number": "applicant.identityDetails.panNumber",
    "ckyc_number": "applicant.identityDetails.ckycNumber",
    "id_expiry_date": "applicant.identityDetails.alternateIdExpiryDate",
    "current_landmark": "residentialAddress.landmark",
    "years_at_current_address": "residentialAddress.yearsAtAddress",
    "months_at_current_address": "residentialAddress.monthsAtAddress",
    "years_in_current_city": "residentialAddress.yearsInCurrentCity",
    "months_in_current_city": "residentialAddress.monthsInCurrentCity",
    "permanent_landmark": "permanentAddress.landmark",
    "accommodation_type": "permanentAddress.ownershipType",
    "employment_type": "employmentDetails.employmentType",
    "company_name": "employmentDetails.companyOrFirmName",
    "designation": "employmentDetails.designation",
    "department": "employmentDetails.department",
    "current_business_stability": "employmentDetails.currentBusinessStabilityYears",
    "total_business_stability": "employmentDetails.totalBusinessStabilityYears",
    "monthly_income": "employmentDetails.monthlyIncome",
    "gross_yearly_income": "employmentDetails.grossYearlyIncome",
    "office_dealer_name": "dealerDetails.dealerName",
    "dealer_code": "dealerDetails.dealerCode",
    "branch_code": "dealerDetails.branchCode",
    "cre_code": "dealerDetails.creCode",
    "loan_amount": "schemeDetails.loanAmount",
    "ltv_percent": "schemeDetails.ltvPercentage",
    "tenure_months": "schemeDetails.tenureMonths",
    "irr_percent": "schemeDetails.irrPercentagePerAnnum",
    "roi_percent": "schemeDetails.roiPercentagePerAnnum",
    "emi_amount": "schemeDetails.emiAmount",
    "processing_fee_percent": "schemeDetails.processingFeePercentage",
    "documentation_charges": "schemeDetails.documentationCharges",
    "pdd_charges": "schemeDetails.postDisbursalDocumentCharges",
    "stamp_charges": "schemeDetails.stampDuty",
    "dsa_subvention": "schemeDetails.dsaSubvention",
    "dealer_subvention": "schemeDetails.dealerSubvention",
}
ADDRESS = (
    "addressLine1 addressLine2 addressLine3 locality city state postalCode country"
)


def application(body):
    data = fields(body, APPLICATION)
    person = get(body, "applicant")
    data["applicant_name"] = scalar(person, "fullName") or joined(
        person, "firstName middleName lastName", " "
    )
    if not data["applicant_name"]:
        invalid("Salesforce applicant name is required.")
    data["id_proof_name_number"] = joined(
        get(person, "identityDetails"), "alternateIdType alternateIdNumber", " "
    )
    data["current_address"] = joined(get(body, "residentialAddress"), ADDRESS, ", ")
    data["permanent_address"] = joined(get(body, "permanentAddress"), ADDRESS, ", ")
    if get(body, "permanentAddress.sameAsCurrentAddress") is True:
        data["permanent_address"] = data["permanent_address"] or data["current_address"]
        if "permanent_landmark" not in data and "current_landmark" in data:
            data["permanent_landmark"] = data["current_landmark"]
    for key, path in (
        ("product_type", "application.applicationType"),
        ("loan_purpose", "application.purposeOfLoan"),
    ):
        value = scalar(body, path)
        if value is not None:
            if not isinstance(value, str):
                invalid("Expected text for a Salesforce checkbox option.")
            value = value.lower().replace("_", " ")
            data[key] = {"purchase of two wheeler": "two wheeler purchase"}.get(
                value, value
            )
    seen = set()
    for index, ref in enumerate(items(body, "references", 2), 1):
        seq = ref.get("referenceSequence", index)
        if type(seq) is not int or seq not in (1, 2) or seq in seen:
            invalid("Invalid reference sequence.")
        seen.add(seq)
        values = fields(
            ref,
            {
                "city": "address.city",
                "state": "address.state",
                "pincode": "address.postalCode",
                "std_code": "stdCode",
                "mobile": "mobileNumber",
                "relationship": "relationshipWithApplicant",
            },
        )
        values["name"] = joined(ref, "firstName lastName", " ")
        values["address"] = joined(
            get(ref, "address"), "addressLine1 addressLine2 addressLine3 locality", ", "
        )
        data.update({f"reference_{seq}_{k}": v for k, v in values.items()})
    for asset in items(body, "assets", 1):
        data.update(
            fields(
                asset,
                {
                    "asset_manufacturer": "manufacturer",
                    "asset_vehicle_name": "vehicleName",
                    "asset_model_variant": "modelOrVariant",
                    "asset_quantity": "quantity",
                    "asset_cost": "vehicleCost",
                },
            )
        )
    return {
        "requestId": scalar(body, "requestMetadata.requestId"),
        "recordId": scalar(body, "application.salesforceOpportunityId"),
        "data": {k: v for k, v in data.items() if v is not None},
    }


KFS = {
    "borrower_name": "borrowerDetails.applicantName",
    "borrower_address": "borrowerDetails.residentialAddress.fullAddress",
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
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value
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
    return " ".join(re.sub(r"<\s*br\s*/?\s*>", " ", value, flags=re.I).split())


FEE_ITEMS = ("processingFee", "documentCharges", "hdfcInsurance", "aigInsurance", "cppInsurance")
PAISE = Decimal("0.01")
CURRENCY = TypeAdapter(Amount)


def fee_amount(value):
    try:
        return CURRENCY.validate_python(amount(value))
    except ValidationError:
        raise DocumentError("INVALID_FINANCIAL_DATA", "Invalid Salesforce amount.") from None


def additional_fee_disclosures(body, data):
    fees = get(body, "feeAndCharges")
    gross = scalar(fees, "additionalProcessingFee.grossAmount")
    net = scalar(fees, "additionalProcessingFee.amountExcludingGST")
    for key, item in (fees or {}).items():
        if key in (*FEE_ITEMS, "additionalProcessingFee") or not isinstance(item, dict):
            continue
        if any(item.get(field) is not None and amount(item[field]) != 0
               for field in ("grossAmount", "amountExcludingGST")):
            raise DocumentError("UNMAPPED_DISCLOSURE", "Unmapped itemized fee.")
    if all(v is None or amount(v) == 0 for v in (gross, net)):
        return
    if gross is None or net is None:
        invalid("Supply both gross and tax-exclusive additional processing fees.")
    gross = fee_amount(gross)
    raw_net = amount(net)
    if raw_net <= 0 or gross < raw_net:
        invalid("Inconsistent additional processing fee amounts.")
    printed_net = fee_amount(raw_net.quantize(PAISE, rounding=ROUND_HALF_UP))
    if not printed_net:
        invalid("Additional processing fee is below display precision.")
    rate = scalar(fees, "gstRate")
    if rate is not None:
        rate = amount(rate)
        if not 0 <= rate <= 100 or (raw_net * (1 + rate / 100)).quantize(
            PAISE, rounding=ROUND_HALF_UP
        ) != gross:
            invalid("Additional processing fee differs from its gross amount and GST rate.")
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
        if gross_amount < net_amount:
            invalid("Gross fee is below its tax-exclusive amount.")
        known_tax += gross_amount - net_amount
    if supplied_tax is None:
        data["total_gst"] = known_tax
    elif fee_amount(supplied_tax) < known_tax:
        invalid("Total GST is below the itemized fee taxes.")


def malayalam_address(text, address):
    """Repair a duplicated Salesforce address prefix only when its parts agree."""
    if not isinstance(text, str):
        return text
    first, second, landmark = (
        clean_text(address.get(key)) for key in ("addressLine1", "addressLine2", "landmark")
    )
    if not all(isinstance(part, str) and part for part in (first, second, landmark)):
        return text
    if first.casefold() != second.casefold():
        return text
    line = re.escape(first)
    prefix = rf"^({line})(?:[ ,]+{line})+[ ,]*(?={re.escape(landmark)}(?:[ ,]|$))"
    return re.sub(prefix, r"\1, ", text, count=1, flags=re.IGNORECASE)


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
            "UNMAPPED_DISCLOSURE", "The KFS mapping has no separate field for the additional fee or APR."
        )
    for fee in FEE_ITEMS:
        obj = get(body, "feeAndCharges." + fee)
        if (
            scalar(obj, "grossAmount") is not None
            and scalar(obj, "amountExcludingGST") is None
        ):
            invalid("Supply the tax-exclusive fee for the printed KFS.")
    data = fields(body, KFS)
    additional_fee_disclosures(body, data)
    account_name = scalar(body, "borrowerDetails.accountName")
    if account_name is not None and (not isinstance(account_name, str) or account_name.strip()):
        data["borrower_name"] = account_name
    if "borrower_address" in data:
        data["borrower_address"] = clean_text(data["borrower_address"])
        if language == "malayalam":
            data["borrower_address"] = malayalam_address(
                data["borrower_address"], get(body, "borrowerDetails.residentialAddress")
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


def normalize(body, query_language, trace_id):
    if not isinstance(body, dict):
        return body
    markers = body.keys() & {"metadata", "requestMetadata"}
    if not markers:
        return body
    if len(markers) != 1 or "data" in body or "formType" in body:
        invalid("Ambiguous Salesforce and flat document envelopes.")
    section = next(iter(markers))
    is_kfs = section == "metadata"
    expected = "TWO_WHEELER_LOAN_KFS" if is_kfs else "DIGITAL_APPLICATION_FORM"
    if scalar(body, section + (".documentType" if is_kfs else ".formType")) != expected:
        raise DocumentError(
            "UNSUPPORTED_DOCUMENT_TYPE", "Unsupported Salesforce document type."
        )
    languages = [
        v
        for v in (
            query_language,
            body.get("language"),
            scalar(body, section + ".language"),
            scalar(body, "metadata.PreferredLanguage") if is_kfs else None,
        )
        if v is not None
    ]
    if (
        not languages
        or any(not isinstance(v, str) for v in languages)
        or len({v.strip().lower() for v in languages}) != 1
    ):
        raise DocumentError(
            "UNSUPPORTED_LANGUAGE", "Supply one requested PDF language."
        )
    result = kfs(body, trace_id, languages[0].strip().lower()) if is_kfs else application(body)
    return {
        **result,
        "language": languages[0],
        "sourceSystem": scalar(body, section + ".sourceSystem"),
        "formType": "TW_KFS" if is_kfs else "TW_APPLICATION_FORM",
    }
