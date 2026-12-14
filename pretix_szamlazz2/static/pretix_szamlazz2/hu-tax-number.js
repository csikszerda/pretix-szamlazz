/* Checks Hungarian tax numbers (adószám) in pretix's VAT ID field before the checkout form is sent.
   The server runs the same check (our pretix patch); this only shows the problem straight away.
   pretix's own submit handler reports fields with a custom validity message like any invalid field. */
(() => {
	"use strict";

	const CHECK_DIGIT_WEIGHTS = [9, 7, 3, 1, 9, 7, 3];
	const VAT_STATUS_CODES = ["1", "2", "3", "4", "5"];

	const isValidCountyCode = (code) => (code >= 2 && code <= 20) || (code >= 22 && code <= 44) || code === 51;

	/** A tax number is 12345678-1-23: an 8-digit base number whose last digit is a check digit,
	    the VAT status digit, and the county code. Spaces, dots, dashes and a HU prefix are allowed. */
	const isValidHungarianTaxNumber = (input) => {
		let digits = input.toUpperCase().replace(/[\s.-]/g, "");
		if (digits.startsWith("HU")) {
			digits = digits.slice(2);
		}
		if (!/^\d{11}$/.test(digits)) {
			return false;
		}
		const weightedSum = CHECK_DIGIT_WEIGHTS.reduce((sum, weight, i) => sum + weight * Number(digits[i]), 0);
		const expectedCheckDigit = (10 - weightedSum % 10) % 10;
		const checkDigit = Number(digits[7]);
		const vatStatus = digits[8];
		const countyCode = Number(digits.slice(9));
		return checkDigit === expectedCheckDigit && VAT_STATUS_CODES.includes(vatStatus) && isValidCountyCode(countyCode);
	};

	const errorMessage = () => document.documentElement.lang.startsWith("hu")
		? "Ez nem érvényes magyar adószám. A formátuma: 12345678-1-23."
		: "This isn't a valid Hungarian tax number. Its format is 12345678-1-23.";

	const watchTaxNumberField = (vatIdInput, countrySelect, customerType) => {
		const updateValidity = () => {
			// customerType is the "business or individual" radio group; the VAT ID field keeps its value when
			// the customer switches to "individual", but isn't used then. Without the choice, it's a business.
			const isHungarianBusiness = countrySelect.value === "HU" && (!customerType || customerType.value === "business");
			const taxNumber = vatIdInput.value.trim();
			const isInvalid = isHungarianBusiness && taxNumber !== "" && !isValidHungarianTaxNumber(taxNumber);
			vatIdInput.setCustomValidity(isInvalid ? errorMessage() : "");
		};
		vatIdInput.form.addEventListener("input", updateValidity);
		vatIdInput.form.addEventListener("change", updateValidity);
		updateValidity();
	};

	const init = () => {
		for (const form of document.forms) {
			const { vat_id: vatIdInput, country: countrySelect, is_business: customerType } = form.elements;
			if (vatIdInput && countrySelect) {
				watchTaxNumberField(vatIdInput, countrySelect, customerType);
			}
		}
	};

	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", init);
	} else {
		init();
	}
})();
