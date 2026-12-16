import { CalendarCheck2, Check, X } from "lucide-react";
import type { PendingAction } from "../types";

interface ConfirmationCardProps {
  action: PendingAction;
  disabled: boolean;
  onDecision: (confirm: boolean) => void;
}

export function ConfirmationCard({
  action,
  disabled,
  onDecision,
}: ConfirmationCardProps) {
  const isBooking = action.tool_name === "book_appointment";
  const title = isBooking ? "Confirm Appointment Booking" : "Confirm Cancellation";

  return (
    <div className="confirm-card" role="region" aria-label={title}>
      <div className="confirm-header">
        <CalendarCheck2 size={16} />
        <span>{title}</span>
      </div>
      <div className="confirm-details">
        {Object.entries(action.arguments).map(([key, val]) => (
          <div key={key} className="confirm-row">
            <span className="confirm-label">{key.replace(/_/g, " ")}</span>
            <span className="confirm-value">{String(val)}</span>
          </div>
        ))}
      </div>
      <div className="confirm-actions">
        <button
          type="button"
          className="btn-confirm"
          disabled={disabled}
          onClick={() => onDecision(true)}
        >
          <Check size={14} />
          Confirm
        </button>
        <button
          type="button"
          className="btn-cancel"
          disabled={disabled}
          onClick={() => onDecision(false)}
        >
          <X size={14} />
          Cancel
        </button>
      </div>
    </div>
  );
}
