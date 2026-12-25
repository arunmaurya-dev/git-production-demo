"""Money maths and ad decisions. Pure functions: same input, same answer, no LLM."""


def unit_economics(product, shop):
    """What one order earns, and the most that can be paid in ads to get it."""
    net_price = product["price"] / (1 + shop["gst_rate"])
    fee = product["price"] * shop["payment_fee_rate"]
    delivered = net_price - product["product_cost"] - product["packing"] - product["shipping"] - fee
    # A refused parcel comes back: the product is resold, the logistics are lost.
    rto_loss = product["packing"] + product["shipping"] + product["return_shipping"]
    r = shop["rto_rate"]
    breakeven = (1 - r) * delivered - r * rto_loss
    # Margin is earned only on delivered orders.
    target = breakeven - (1 - r) * net_price * shop["target_margin_rate"]
    return {
        "sku": product["sku"],
        "price": product["price"],
        "net_price": round(net_price, 2),
        "profit_if_delivered": round(delivered, 2),
        "loss_if_refused": round(rto_loss, 2),
        "rto_rate": r,
        "max_ad_cost_per_order": round(breakeven, 2),
        "target_ad_cost_per_order": round(target, 2),
    }


def judge_ad(spend, orders, budget, econ, min_budget=100, raise_rate=0.20):
    """Return {decision, new_budget, reason}. decision: pause | hold | raise | cut."""
    most, target = econ["max_ad_cost_per_order"], econ["target_ad_cost_per_order"]

    def out(decision, reason, new_budget=None):
        return {"decision": decision, "new_budget": new_budget, "reason": reason}

    if most <= 0:
        return out("pause", "This product loses money per order even with free ads. Fix price or costs first.")
    if orders == 0:
        if spend >= 2 * most:
            return out("pause", f"No orders after ₹{spend:.0f}, which is 2x the ₹{most:.0f} maximum per order.")
        return out("hold", f"No orders yet, but only ₹{spend:.0f} spent. Too early to judge.")

    cost = spend / orders
    if orders < 5:
        if cost > 2 * most:
            return out("pause", f"₹{cost:.0f} per order is over 2x the ₹{most:.0f} maximum.")
        return out("hold", f"Only {orders} orders. It may be luck.")
    if cost <= target:
        return out("raise", f"₹{cost:.0f} per order is under the ₹{target:.0f} target.",
                   int(budget * (1 + raise_rate)))
    if cost <= most:
        return out("hold", f"₹{cost:.0f} per order is profitable but over the ₹{target:.0f} target.")
    if cost <= 1.3 * most:
        smaller = int(budget * 0.7)
        if smaller < min_budget:
            return out("pause", f"₹{cost:.0f} per order loses money and the budget is already at the minimum.")
        return out("cut", f"₹{cost:.0f} per order is slightly over the ₹{most:.0f} maximum. Test a new creative.",
                   smaller)
    return out("pause", f"₹{cost:.0f} per order is clearly over the ₹{most:.0f} maximum.")
