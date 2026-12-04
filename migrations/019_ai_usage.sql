-- Billed tokens per model call, to see what the AI actually costs per shipment.
-- NULL when the call never reached the model (no key, timeout, network).
ALTER TABLE ai_calls
    ADD COLUMN input_tokens  integer CHECK (input_tokens >= 0),
    ADD COLUMN output_tokens integer CHECK (output_tokens >= 0);
