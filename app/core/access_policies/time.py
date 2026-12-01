"""Time off and attendance."""

ENDPOINTS: dict[str, str] = {
    # ── Timesheets ──────────────────────────────────────────────────────────
    "GET /timesheets/projects": "reference: the projects open for logging time.",
    "GET /timesheets/me": (
        "own: the caller's own week, by user.employee_id from the token; takes no person id."
    ),
    "PUT /timesheets/me": "own: the caller's own week, by user.employee_id from the token.",
    "POST /timesheets/me/submit": (
        "own: submits the caller's own week, by user.employee_id from the token."
    ),
    "GET /timesheets/pending": (
        "permissions: weeks whose approval chain's current step names the caller or someone "
        "they stand in for, older weeks from their reporting line, everything for HR; never "
        "the caller's own."
    ),
    "POST /timesheets/{timesheet_id}/decide": (
        "permissions: the current step's approver, their delegate or HR (the line manager "
        "or HR for a week from before chains); never the caller's own week."
    ),
    "GET /attendance/regularisations/pending": (
        "scoped:corrections_to_decide: corrections whose approval chain's current step (the "
        "direct manager, for older ones) names the caller or someone they stand in for; HR "
        "only where nobody else can decide. Never the caller's own."
    ),
    "PATCH /attendance/regularisation/{regularisation_id}": (
        "permissions: the current step's approver (the direct manager for a request from "
        "before chains) or their delegate, and HR only where nobody else can decide; never "
        "the caller's own."
    ),
    "POST /attendance/regularisations/decide": (
        "scoped:await decide_regularisation(: each request goes through the single decision "
        "and its checks on who may decide it. One the caller may not decide is reported "
        "and left alone."
    ),
    "GET /attendance/punches/{punch_id}/photo": (
        "scoped:require_manager_or_hr: the person's own punch photo, or their manager line and HR."
    ),
    "GET /attendance/map-config": (
        "reference: which map the portal draws and its browser key; the same for everyone, "
        "takes no person id."
    ),
    "GET /attendance/kiosk-pin": (
        "own: whether the caller has a kiosk PIN, by user.employee_id from the token; "
        "takes no person id."
    ),
    "PUT /attendance/kiosk-pin": (
        "own: sets the caller's own kiosk PIN, by user.employee_id from the token."
    ),
    "GET /attendance/shift-swaps": (
        "own: swaps the caller asked for or was asked into, by user.employee_id from the "
        "token; takes no person id."
    ),
    "POST /attendance/shift-swaps": (
        "own: the requester is always the caller (user.employee_id from the token); the "
        "body names only the colleague asked."
    ),
    "POST /attendance/shift-swaps/{swap_id}/respond": (
        "permissions: only the colleague named on the swap may answer it; the service "
        "compares the token's employee id with the swap."
    ),
    "POST /attendance/shift-swaps/{swap_id}/cancel": (
        "permissions: only the requester may withdraw; the service compares the token's "
        "employee id with the swap."
    ),
    "GET /attendance/overtime/mine": (
        "own: the caller's own overtime, by user.employee_id from the token; takes no person id."
    ),
    "GET /leave/types": "reference: the leave catalogue.",
    "GET /leave/holidays": "reference: the holiday calendar.",
    "GET /me/calendar-feed": (
        "own: whether the caller has a calendar link, by user.id from the token; takes no "
        "person id."
    ),
    "POST /me/calendar-feed": (
        "own: makes the caller's own calendar link, by user.id from the token; the team is "
        "only the caller's direct reports, by user.employee_id."
    ),
    "DELETE /me/calendar-feed": "own: turns off the caller's own calendar link, by user.id.",
    "GET /leave/requests": (
        "permissions: own requests, a manager's reporting line, or everybody's "
        "decided ones for HR. Reasons are routinely medical."
    ),
    "GET /leave/policies": (
        "reference: the policy catalogue - quotas, accrual and notice rules, "
        "about nobody in particular."
    ),
    "GET /leave/balances": (
        "permissions: your own balances, a manager's reporting line, or anybody's for HR."
    ),
    "POST /leave/requests/preview": (
        "permissions: your own request unless HR is raising one on somebody's behalf."
    ),
    "POST /leave/requests": (
        "permissions: your own request unless HR is raising one on somebody's behalf."
    ),
    "GET /leave/approvals": (
        "permissions: pending requests whose current step names the caller or someone "
        "they stand in for; HR only where nobody else can decide. Never the caller's own."
    ),
    "POST /leave/requests/{request_id}/approve": (
        "permissions: the current step's approver or their delegate, and HR only where "
        "nobody else can decide; never the person on leave."
    ),
    "POST /leave/requests/{request_id}/reject": (
        "permissions: the current step's approver or their delegate, and HR only where "
        "nobody else can decide; never the person on leave."
    ),
    "POST /leave/requests/{request_id}/cancel": (
        "permissions: the owner before the leave starts, or HR once it is approved."
    ),
    "GET /leave/who-is-out": (
        "permissions: everybody sees who is out on approved leave; the leave type only for "
        "self, the reporting line and HR, and pending requests only for self and the "
        "reporting line (HR only where nobody else can decide)."
    ),
    "GET /leave/settings": (
        "reference: the optional-holiday quota and comp-off expiry, about nobody in particular."
    ),
    "GET /leave/optional-holidays": (
        "permissions: the caller's own optional holidays and choices; needs an employee record."
    ),
    "POST /leave/optional-holidays/{holiday_id}": (
        "permissions: only for yourself - a floating holiday is the employee's own choice."
    ),
    "DELETE /leave/optional-holidays/{holiday_id}": (
        "permissions: only for yourself - a floating holiday is the employee's own choice."
    ),
    "GET /leave/balances/team": (
        "permissions: a manager's reporting line, or everybody for HR; refused to "
        "somebody with no reports."
    ),
    "GET /leave/balances/team.csv": (
        "permissions: a manager's reporting line, or everybody for HR; recorded as an export."
    ),
    "GET /leave/balances/history": (
        "permissions: your own balance history, a manager's reporting line, or anybody's for HR."
    ),
    "POST /leave/attachments": (
        "permissions: a signed-in employee (or HR) stores a file under their own tenant; "
        "the key it returns is refused on any other tenant's request."
    ),
    "GET /leave/requests/{request_id}/document": (
        "permissions: the person, their reporting line, the approvers the chain names, "
        "or HR once it is decided. Every download is audited."
    ),
    "GET /leave/comp-off": (
        "permissions: own claims, a manager's reporting line, or everybody's decided ones for HR."
    ),
    "POST /leave/comp-off": (
        "permissions: your own claim unless HR is raising one on somebody's behalf."
    ),
    "GET /leave/comp-off/approvals": (
        "permissions: pending claims naming the caller, or someone they stand in for, as "
        "approver; HR only where nobody else can decide. Never the caller's own."
    ),
    "POST /leave/comp-off/{claim_id}/approve": (
        "permissions: the named approver or their delegate, and HR only where nobody else "
        "can decide; never the claimant."
    ),
    "POST /leave/comp-off/{claim_id}/reject": (
        "permissions: the named approver or their delegate, and HR only where nobody else "
        "can decide; never the claimant."
    ),
    "POST /leave/comp-off/{claim_id}/cancel": (
        "permissions: the claimant while it is pending, or HR where nobody else can decide it."
    ),
    "POST /attendance/punch": (
        "permissions: your own punch unless HR; a punch you record for yourself is "
        "timestamped by the server and cannot claim a device source."
    ),
    "GET /attendance/corrections/allowance": (
        "permissions: how many correction requests are left for your own month, your "
        "reporting line's as their manager, or anyone's for HR (review.viewable_employee)."
    ),
    "GET /attendance/punches": (
        "permissions: your own punches, your reporting line's as their manager, or HR."
    ),
    "GET /attendance/day": (
        "permissions: your own attendance, your reporting line's as their manager, or HR."
    ),
    "GET /attendance/period": (
        "permissions: your own period, your reporting line's as their manager, or HR."
    ),
    "POST /attendance/regularisation": "permissions: your own regularisation unless HR.",
    "POST /attendance/regularisations/range": (
        "permissions: your own on-duty or work-from-home days unless HR."
    ),
    "GET /attendance/regularisations": (
        "permissions: your own regularisations, or anybody's decided ones for HR."
    ),
    "POST /attendance/regularisations/{regularisation_id}/cancel": (
        "permissions: only the person the regularisation is about may withdraw it."
    ),
    "GET /attendance/locks": "reference: which payroll periods are locked.",
    "POST /attendance/visits": (
        "own: visit in for the caller's own employee record, from the token; the server "
        "stamps the time."
    ),
    "POST /attendance/visits/{visit_id}/end": (
        "scoped:_own_employee: visit out only on a visit whose employee is the caller's own."
    ),
    "GET /attendance/visits/mine": "own: the caller's own visits, by the token's employee.",
    "GET /attendance/visits/{visit_id}/photo": (
        "scoped:require_manager_or_hr: the person's own visit selfie, or their manager "
        "line and HR."
    ),
    "GET /attendance/settings": (
        "reference: the workspace's punch-location rule, about nobody in particular."
    ),
}
