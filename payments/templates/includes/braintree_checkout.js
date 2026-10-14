const submitButton = document.querySelector('#submit-button');
const submitButtonLabel = document.querySelector('#submit-button-label');
const data = {{ frappe.form_dict | json }};
const customerData = {{ customer_data | json }};
// Set once the Hosted Fields are ready; the submit button stays disabled until then.
let hostedFieldsInstance = null;
// @dokos: v2 sessions arrive as ?psl=<correlation_id>; v1 still carries the full parameter set.
const psl = data.psl || null;

// @dokos: the payer fills in billing details before paying; 3D Secure 2 needs them (origin 336e373).
const billingFields = [
	'email',
	'billing-phone',
	'billing-given-name',
	'billing-surname',
	'billing-street-address',
	'billing-extended-address',
	'billing-locality',
	'billing-postal-code',
].reduce(function (fields, fieldName) {
	fields[fieldName] = {
		input: document.getElementById(fieldName),
		help: document.getElementById('help-' + fieldName),
		optional: !document.getElementById(fieldName).required
	};

	const field = fields[fieldName];
	const events = 'focus blur'.split(' ')
	events.forEach(event => {
		field.input.addEventListener(event, function () {
			clearFieldValidations(field);
			validateBillingFields();
			refreshSubmitButton();
		});
	})

	return fields;
}, {});

function clearFieldValidations(field) {
	field.help.innerText = '';
	field.help.parentNode.classList.remove('has-error');
}


function validateBillingFields(showErrors = true) {
	var isValid = true;

	Object.keys(billingFields).forEach(function (fieldName) {
		var fieldEmpty = false;
		var field = billingFields[fieldName];

		if (field.optional) {
			return;
		}

		fieldEmpty = field.input.value.trim() === '';

		if (fieldEmpty) {
			isValid = false;
			if (!showErrors) {
				return;
			}
			field.help.innerText = __("Field cannot be blank.");
			field.help.parentNode.classList.add('has-error');
		} else if (showErrors) {
			clearFieldValidations(field);
		}
	});

	return isValid;
}


function prepopulate_data() {
	Object.keys(customerData).map(value => {
		if (customerData[value]) {
			billingFields[value].input.value = customerData[value];
		}
	})
}

function isCardComplete() {
	if (!hostedFieldsInstance) return false;
	const fields = hostedFieldsInstance.getState().fields;
	return Object.keys(fields).every(key => fields[key].isValid);
}

function refreshSubmitButton() {
	if (validateBillingFields(false) && isCardComplete()) {
		submitButton.removeAttribute('disabled');
	} else {
		submitButton.setAttribute('disabled', 'disabled');
	}
}

function setProcessing(processing) {
	if (processing) {
		submitButton.setAttribute('disabled', 'disabled');
		submitButtonLabel.dataset.label = submitButtonLabel.innerText;
		submitButtonLabel.innerText = __('Processing...');
	} else {
		submitButtonLabel.innerText = submitButtonLabel.dataset.label || submitButtonLabel.innerText;
		refreshSubmitButton();
	}
}

function showWarning(message) {
	$('#warning-msg').html(message);
	$('.warning').show();
}

function hideWarning() {
	$('.warning').hide();
}

const createHostedFields = clientInstance => braintree.hostedFields.create({
	client: clientInstance,
	styles: {
		'input': { 'font-size': '14px' },
		'.invalid': { 'color': '#e03636' },
	},
	fields: {
		cardholderName: {
			container: '#bt-cardholder-name',
			internalLabel: __('Cardholder name'),
		},
		number: {
			container: '#bt-card-number',
			internalLabel: __('Card number'),
			placeholder: '4111 1111 1111 1111',
		},
		expirationDate: {
			container: '#bt-expiration-date',
			internalLabel: __('Expiration date'),
			placeholder: __('MM/YY'),
		},
		cvv: {
			container: '#bt-cvv',
			internalLabel: __('Security code'),
			placeholder: '123',
		},
		postalCode: {
			container: '#bt-postal-code',
			internalLabel: __('Postal code'),
			prefill: customerData['billing-postal-code'] || undefined,
		},
	},
});

// @dokos: PayPal (vault flow) is offered only when the merchant account has it enabled.
// A PayPal failure must not prevent card payments, so it resolves to null instead of rejecting.
const createPayPalCheckout = clientInstance => {
	if (!clientInstance.getConfiguration().gatewayConfiguration.paypalEnabled) {
		return Promise.resolve(null);
	}

	return braintree.paypalCheckout.create({ client: clientInstance })
		.then(paypalCheckout => paypalCheckout.loadPayPalSDK({ vault: true }))
		.catch(error => {
			console.warn(error);
			return null;
		});
}

braintree.client.create({
	authorization: "{{ client_token }}",
}).then(function (clientInstance) {
	return Promise.all([
		createHostedFields(clientInstance),
		braintree.threeDSecure.create({ client: clientInstance, version: 2 }),
		createPayPalCheckout(clientInstance),
	]);
}).then(function ([hostedFields, threeDSecure, paypalCheckout]) {
	hostedFieldsInstance = hostedFields;
	prepopulate_data()
	// v2: the Payment Session Log already exists (created by PaymentController.initiate).
	const sessionReady = psl ? Promise.resolve() : initiate_payment_session();
	return sessionReady.then(() => {
		addCardListeners(hostedFields, threeDSecure);
		if (paypalCheckout) {
			return addPayPal(paypalCheckout);
		}
	});
}).catch(function (error) {
	processError(error)
});

const addCardListeners = (hostedFields, threeDSecure) => {
	submitButton.addEventListener('click', function (e) {
		e.preventDefault();
		if (!validateBillingFields() || !isCardComplete()) {
			return;
		}

		hideWarning();
		setProcessing(true);

		hostedFields.tokenize().then(function (payload) {
			return threeDSecure.verifyCard({
				amount: "{{ amount }}",
				nonce: payload.nonce,
				bin: payload.details.bin,
				email: billingFields.email.input.value,
				billingAddress: {
					givenName: billingFields['billing-given-name'].input.value,
					surname: billingFields['billing-surname'].input.value,
					phoneNumber: billingFields['billing-phone'].input.value.replace(/[\(\)\s\-]/g, ''), // remove (), spaces, and - from phone number
					streetAddress: billingFields['billing-street-address'].input.value,
					extendedAddress: billingFields['billing-extended-address'].input.value,
					locality: billingFields['billing-locality'].input.value,
					postalCode: billingFields['billing-postal-code'].input.value,
				},
				onLookupComplete: function (lookupData, next) {
					next();
				},
			});
		}).then(function (payload) {
			// @dokos: accept the card only if 3D Secure shifted, or could shift, the liability (origin 336e373).
			if (payload.liabilityShifted || payload.liabilityShiftPossible) {
				submitPayment(payload);
			} else {
				showWarning(__("The bank could not authenticate this card. Please try again or contact your bank."));
				['number', 'expirationDate', 'cvv'].forEach(field => hostedFields.clear(field));
				setProcessing(false);
			}
		}).catch(function (error) {
			// Invalid card details or a cancelled 3D Secure challenge: let the payer try again.
			showWarning(error.message);
			setProcessing(false);
		});
	});

	hostedFields.on('validityChange', refreshSubmitButton);
	hostedFields.on('empty', refreshSubmitButton);
}

const addPayPal = paypalCheckout => {
	$('#bt-payment-methods').prop('hidden', false);
	document.querySelectorAll('input[name="bt-payment-method"]').forEach(radio => {
		radio.addEventListener('change', function () {
			const isPayPal = this.value === 'paypal';
			$('#bt-card').prop('hidden', isPayPal);
			$('#bt-paypal').prop('hidden', !isPayPal);
			$(submitButton).prop('hidden', isPayPal);
			hideWarning();
		});
	});

	return paypal.Buttons({
		fundingSource: paypal.FUNDING.PAYPAL,
		// Same billing information requirement as the card payment.
		onClick: (clickData, actions) => validateBillingFields() ? actions.resolve() : actions.reject(),
		createBillingAgreement: () => paypalCheckout.createPayment({ flow: 'vault' }),
		onApprove: approveData => paypalCheckout.tokenizePayment(approveData).then(submitPayment),
		onError: error => showWarning(error.message),
	}).render('#bt-paypal-button');
}

const submitPayment = payload => {
	const call = psl
		? {
			method: "payments.templates.pages.braintree_checkout.make_payment_v2",
			args: { "psl": psl, "nonce": payload.nonce },
		}
		: {
			method: "payments.templates.pages.braintree_checkout.make_payment",
			args: { "payload_nonce": payload.nonce, "data": data },
		};

	frappe.call({
		...call,
		type: "POST",
		freeze: true,
		headers: { "X-Requested-With": "XMLHttpRequest" },
	})
		.then(r => {
			// v2 always returns a redirect_to (success or failure); v1 gates it on a status field.
			if (!r.message) return;
			if (psl) {
				if (r.message.redirect_to) window.location.href = r.message.redirect_to
			} else if (r.message.status == "Completed" || r.message.status == "Error") {
				window.location.href = r.message.redirect_to
			}
		})
}

const processError = error => {
	submitButton.style.display = "none"
	$('#error-msg').html(error.message);
	$('.error').show()
}

const initiate_payment_session = () => {
	return frappe.call({
		method: "payments.payment_gateways.doctype.braintree_settings.braintree_settings.initiate_payment_session",
		args: {
			"reference_doctype": data.reference_doctype,
			"reference_name": data.reference_docname,
		}
	})
}
