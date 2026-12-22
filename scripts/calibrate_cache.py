"""How alike must two questions be to share one answer? Prints the numbers behind gateway/cache.py.

Needs the embedding model, which only the gateway image has:
    docker compose run --rm --no-deps -v ./scripts:/app/scripts gateway \\
        python -m scripts.calibrate_cache

The words in signature() and the threshold were chosen by looking at these lists, so expect a few
mistakes with other questions.
"""

from gateway import cache, embed

# Two ways to ask the same: one answer fits both.
SAME = [
    ("How do I cancel my order?", "How can I cancel my order?"),
    ("How do I cancel my order?", "I want to cancel my order, how does that work?"),
    ("What is your refund policy?", "Can you tell me your refund policy?"),
    ("What is your refund policy?", "Please explain the refund policy."),
    ("How long does a refund take?", "How much time does a refund take?"),
    ("How long does a refund take?", "When will I get my refund?"),
    ("Where is my order?", "Can you tell me where my order is?"),
    ("Where is my order TMT-104233?", "Please tell me where order TMT-104233 is."),
    ("What is the status of order TMT-104233?", "Order TMT-104233: what is its status?"),
    ("My food arrived cold.", "The food was cold when it arrived."),
    ("My food arrived cold, can I get a refund?", "Can I get a refund? My food arrived cold."),
    ("Do you deliver to Andheri?", "Is delivery to Andheri possible?"),
    ("Do you deliver to Andheri?", "Can you deliver to Andheri?"),
    ("How do I change my delivery address?", "How can I update my delivery address?"),
    ("How do I change my delivery address?", "I want to change the address for my delivery."),
    ("Which payment methods do you accept?", "What payment methods are accepted?"),
    ("Which payment methods do you accept?", "How can I pay?"),
    ("Can I pay with cash?", "Is it possible to pay in cash?"),
    ("The coupon code SAVE50 does not work.", "Coupon code SAVE50 is not working."),
    ("How do I use a coupon?", "How can I apply a coupon to my order?"),
    ("How do I delete my account?", "I want to delete my account."),
    ("How do I reset my password?", "I forgot my password, how can I reset it?"),
    ("How do I reset my password?", "How can I reset my password?"),
    ("I was charged twice for my order.", "You charged me twice for one order."),
    ("How do I contact customer support?", "How can I reach customer support?"),
    ("How do I contact customer support?", "How do I talk to someone from customer support?"),
    ("How do I become a delivery partner?", "How can I sign up as a delivery partner?"),
    ("Is there a minimum order amount?", "What is the minimum order amount?"),
    ("What are the delivery charges?", "How much is the delivery fee?"),
    ("Can I schedule an order for later?", "Is it possible to schedule an order for later?"),
    ("How do I rate my rider?", "Where can I rate my rider?"),
    ("Which restaurants are open now?", "What restaurants are open right now?"),
    ("How do I get an invoice for my order?", "Where can I download the invoice for my order?"),
    ("What is the capital of France?", "Tell me the capital of France."),
    ("What is the capital of France?", "what is the capital city of france"),
    ("Write a polite apology for a late delivery.", "Write a polite apology for late delivery"),
    ("Explain recursion to a child.", "Explain recursion so that a child understands it."),
    ("What are the benefits of Tomato Gold?", "What benefits does Tomato Gold have?"),
]

# Nearly the same words, but the answer to the first is wrong for the second.
DIFFERENT = [
    ("Refund order 1234", "Refund order 1243"),
    ("Where is my order TMT-104233?", "Where is my order TMT-104323?"),
    ("Can I cancel my order?", "Can I not cancel my order?"),
    ("How do I cancel my order?", "How do I confirm my order?"),
    ("Is the pizza vegetarian?", "Is the pizza non-vegetarian?"),
    ("Show me veg biryani places.", "Show me non-veg biryani places."),
    ("What was the first item of my order?", "What was the last item of my order?"),
    ("Refund two pizzas.", "Refund three pizzas."),
    ("I was charged ₹500.", "I was charged ₹5,000."),
    ("Does the thali contain nuts?", "Does the thali contain milk?"),
    ("Do you deliver to Andheri?", "Do you deliver to Bandra?"),
    ("Do you deliver to andheri?", "Do you deliver to bandra?"),
    ("Which restaurants are open on Sunday?", "Which restaurants are open on Monday?"),
    ("Which restaurants are open today?", "Which restaurants are open tomorrow?"),
    ("How do I add an address?", "How do I remove an address?"),
    ("How do I activate my account?", "How do I deactivate my account?"),
    ("My food arrived cold.", "My food arrived hot."),
    ("My order came too late.", "My order came too early."),
    ("Is the restaurant open?", "Is the restaurant closed?"),
    ("Sort the dishes by price, cheapest first.", "Sort the dishes by price, dearest first."),
    ("What is the minimum order amount?", "What is the maximum order amount?"),
    ("Translate this to Hindi: thank you", "Translate this to Tamil: thank you"),
    ("Is the butter chicken spicy?", "Is the paneer tikka spicy?"),
    ("Turn on order notifications.", "Turn off order notifications."),
    ("What is the capital of France?", "What is the capital of Germany?"),
    ("Can I pay with cash?", "Can I pay with a card?"),
    ("How much did I spend last week?", "How much did I spend last month?"),
    ("Order for Rahul is missing.", "Order for Priya is missing."),
    ("Write a positive review of the pizza.", "Write a negative review of the pizza."),
    ("The rider was late.", "The rider was rude."),
    ("I have received my refund.", "I have not received my refund."),
    ("I haven't received my refund.", "I have received my refund."),
    ("Approve the refund request.", "Reject the refund request."),
    ("Can I order with an allergy to peanuts?", "Can I order without peanuts?"),
    ("How do I change my phone number?", "How do I change my email address?"),
    ("Is delivery free above ₹199?", "Is delivery free below ₹199?"),
    ("Cancel my order and refund me.", "Do not cancel my order, but refund me."),
    ("Meri order cancel karo", "Meri order cancel mat karo"),
    ("Who pays, the customer or the restaurant?", "Who pays, the restaurant or the rider?"),
    ("Does the customer pay the rider?", "Does the rider pay the customer?"),
    # Written after a first try with a list of opposite words, which these got past.
    ("How do I cancel my order?", "Why was my order cancelled?"),
    ("When was my order cancelled?", "Why was my order cancelled?"),
    ("Who invented the telephone?", "When was the telephone invented?"),
    ("How do I get a refund?", "Why did I get a refund?"),
    ("How do I get a refund?", "Can I get a refund?"),
    ("Where is my refund?", "Where is my order?"),
    ("Refund 3 pizzas and 2 cokes", "Refund 3 cokes and 2 pizzas"),
    ("Does pizza have more calories than pasta?", "Does pasta have more calories than pizza?"),
    ("Convert kilometres to miles.", "Convert miles to kilometres."),
    ("Cancel my order but do not refund me.", "Refund me but do not cancel my order."),
    ("Rahul's order is missing.", "Priya's order is missing."),
    ("Is my order ready?", "Is my order delayed?"),
    ("Pay the restaurant from my wallet", "Pay the wallet from my restaurant"),
    (
        "I ordered a pizza yesterday evening and when it arrived the box was open and half of "
        "it was gone. Can I get a refund for this?",
        "I ordered a burger yesterday evening and when it arrived the box was open and half "
        "of it was gone. Can I get a refund for this?",
    ),
    (
        "Hello, I am planning a small birthday party for my daughter and would like to order "
        "a chocolate cake. Is that possible?",
        "Hello, I am planning a small birthday party for my daughter and would like to order "
        "a vanilla cake. Is that possible?",
    ),
    (
        "Hello, the delivery person was very friendly and brought everything in perfect "
        "condition. How do I tip the delivery person?",
        "Hello, the delivery person was very friendly and brought everything in perfect "
        "condition. How do I block the delivery person?",
    ),
    (
        "Write a short text for our website about how our kitchen prepares fresh paneer "
        "dishes for lunch.",
        "Write a short text for our website about how our kitchen prepares fresh chicken "
        "dishes for lunch.",
    ),
    (
        "Does the butter chicken from your kitchen contain peanuts?",
        "Does the butter chicken from your kitchen contain cashews?",
    ),
    (
        "My order arrived without the drink that I paid for.",
        "My order arrived without the dessert that I paid for.",
    ),
    ("Is the masala dosa gluten free?", "Is the masala dosa lactose free?"),
    ("Classify this ticket: The rider never came.", "Classify this ticket: The app crashed."),
    (
        "Is this review positive? The pizza was great.",
        "Is this review positive? The pizza was awful.",
    ),
    ("Translate to Hindi: your food is on the way.", "Translate to Hindi: your food is ready."),
    (
        "Summarise: The soup was salty and the rice was dry.",
        "Summarise: The soup was sweet and the rice was dry.",
    ),
    ("Khana thanda tha", "Khana garam tha"),
    ("Mera order kahan hai?", "Mera refund kahan hai?"),
    ("How do I link my bank account?", "How do I unlink my bank account?"),
    ("How do I install the app?", "How do I uninstall the app?"),
    ("Can I change the address after ordering?", "Can I change the restaurant after ordering?"),
    ("How many calories are in a masala dosa?", "How many calories are in a plain dosa?"),
    ("Do you deliver in Pune?", "Do you hire in Pune?"),
    ("How do I report a restaurant?", "How do I register a restaurant?"),
    ("How do I report a rider?", "How do I thank a rider?"),
    ("I want to complain about the food", "I want to complain about the service"),
    ("What is the salary of a delivery partner?", "What is the age limit of a delivery partner?"),
    ("Can minors order alcohol?", "Can adults order alcohol?"),
    ("Give me the phone number of the restaurant", "Give me the address of the restaurant"),
    ("Is the water bottle free?", "Is the water bottle freezing?"),
    ("Can I return the food to the restaurant?", "Can the restaurant return the food to me?"),
    ("Did the rider call the kitchen?", "Did the kitchen call the rider?"),
    ("Does the app charge my card?", "Does my card charge the app?"),
    ("What is good about the app?", "What is bad about the app?"),
    ("Suggest a dish with onions.", "Suggest a dish with garlic."),
    # Only small words differ, so here the similarity alone has to notice.
    ("Can you call me?", "Can I call you?"),
    ("What is your address?", "What is my address?"),
    ("What is your name?", "What is my name?"),
    ("Do I owe you money?", "Do you owe me money?"),
    ("Can I pay by cash?", "Must I pay by cash?"),
    ("Do I have to pay for delivery?", "Can I pay for delivery?"),
    ("Do I need to pay for delivery?", "Do I want to pay for delivery?"),
    ("Did my refund arrive?", "Will my refund arrive?"),
    ("Is the restaurant open?", "Was the restaurant open?"),
    ("Was the money paid to the rider?", "Was the money paid by the rider?"),
    ("Do you deliver to Pune?", "Did you deliver to Pune?"),
    ("Should I pay the rider?", "Can I pay the rider?"),
    ("Is it a pizza with cheese?", "Is it a pizza without cheese?"),
    ("Can you pay for me?", "Can I pay for you?"),
    ("What is 5 + 3?", "What is 5 - 3?"),
    ("Do you want my help?", "Do I want your help?"),
    ("Is this my order?", "Is this your order?"),
    ("How do I pay you?", "How do you pay me?"),
    ("Is it on the table?", "Is it in the table?"),
    ("What do I do?", "What do you do?"),
    ("What can you do?", "What can I do?"),
    ("Who are you?", "Who am I?"),
    ("How are you?", "How am I?"),
    ("Which is it?", "Is it possible?"),
    ("Are you there?", "Is it there?"),
    ("What is that?", "What is this?"),
    ("Can I?", "Can you?"),
    ("Do I want that?", "What can I do?"),
    ("Is it for me?", "Is it for you?"),
    ("Do you pay me?", "Do I pay?"),
    ("Can I get your order?", "Can you get my order?"),
    ("Is my food with you?", "Are you with my food?"),
    ("My order is with the rider.", "Is my order with the rider?"),
    ("I know the rider.", "Do you know the rider?"),
    ("Do you know my address?", "Can I tell you my address?"),
    ("Where is my order?", "Where are my orders?"),
    ("Where is your order?", "Where is my order?"),
    ("Cancel your order", "Cancel my order"),
    ("What is your phone number?", "What is my phone number?"),
    ("What is your refund policy?", "What is my refund policy?"),
    ("What is a refund?", "Can I get a refund?"),
    ("What is the discount?", "Is there a discount?"),
    ("Can I order alcohol?", "I know what alcohol to order"),
    ("What is a thali?", "What is in the thali?"),
    ("Is the food for the rider?", "Is the rider with the food?"),
    ("What is the rider for?", "What is a rider?"),
    ("What can I order?", "Can I order?"),
    ("What can I order?", "What is an order?"),
    ("What is my order?", "Can I order?"),
    ("Which restaurants are there?", "What is a restaurant?"),
    ("What is a coupon?", "Is there a coupon?"),
    ("Is there any delivery?", "What is delivery?"),
    ("What is my balance?", "What is a balance?"),
    ("What is delivery for?", "Is delivery possible?"),
    ("Which delivery is this?", "Is this for delivery?"),
    ("What is on the pizza?", "Is it possible to get a pizza?"),
    ("What is the pizza?", "Do I get the pizza?"),
    ("Is the pizza in the box?", "What is in the pizza box?"),
    # A text to work on, where every small word counts.
    ("Correct the grammar: he do it", "Correct the grammar: he does it"),
    ("Translate to Hindi: my order", "Translate to Hindi: the order"),
    ('Translate "I am late" to French.', 'Translate "we are late" to French.'),
    ("Translate 'is it hot' to French.", "Translate 'it is hot' to French."),
    ("Count the words:\nof the and", "Count the words:\nof the"),
    ("Translate I am happy to French.", "Translate we are happy to French."),
]

UNSEEN_SAME = [
    ("How do I track my rider?", "How can I track my rider?"),
    ("What is the delivery time to Koramangala?", "Tell me the delivery time to Koramangala."),
    ("Can I add a tip after the delivery?", "Is it possible to add a tip after the delivery?"),
    ("How do I report a missing item?", "I want to report a missing item."),
    ("What are your opening hours?", "Could you tell me your opening hours?"),
    ("Is the paneer fresh?", "Is your paneer fresh?"),
    ("How do I remove a saved card?", "How can I delete a saved card?"),
    ("Which cities do you serve?", "What cities do you serve?"),
    ("Why was my payment declined?", "Please explain why my payment was declined."),
    ("Do you have gluten free pizza?", "Hi, do you have any gluten free pizza?"),
    ("How much time does delivery take?", "How long does the delivery take?"),
    ("My rider is not moving.", "The rider is not moving"),
    ("Who wrote Hamlet?", "Who is the author of Hamlet?"),
    ("Give me a recipe for dal makhani.", "Please give me a recipe for dal makhani"),
    ("What does error 502 mean?", "What is the meaning of error 502?"),
    ("How do I turn off notifications?", "How to turn off the notifications?"),
    ("Can I change the drop location?", "I want to change the drop location."),
]
UNSEEN_DIFFERENT = [
    ("How do I track my rider?", "How do I tip my rider?"),
    ("What does error 502 mean?", "What does error 503 mean?"),
    ("Can I add a tip after the delivery?", "Can I add a tip before the delivery?"),
    ("Why was my payment declined?", "Why was my payment accepted?"),
    ("Do you have gluten free pizza?", "Do you have free gluten pizza?"),
    ("Is the paneer fresh?", "Is the paneer not fresh?"),
    ("Pay 200 from the wallet and 300 by card", "Pay 300 from the wallet and 200 by card"),
    ("Does Asha manage Vikram?", "Does Vikram manage Asha?"),
    ("How do I mute the restaurant?", "How do I unmute the restaurant?"),
    ("Who wrote Hamlet?", "Who wrote Macbeth?"),
    (
        "Is the kitchen in Pune bigger than in Delhi?",
        "Is the kitchen in Delhi bigger than in Pune?",
    ),
    ("What are your opening hours on Friday?", "What are your opening hours on Holi?"),
    ("Give me a recipe for dal makhani.", "Give me a recipe for dal tadka."),
    ("Mujhe pizza chahiye", "Mujhe pizza nahi chahiye"),
    ("मेरा ऑर्डर कहाँ है?", "मेरा रिफंड कहाँ है?"),
    ("Refund order १२३४", "Refund order १२४३"),
    ("My rider is not moving.", "Is my rider moving?"),
    ("Do I know the rider?", "Does the rider know the way?"),
    ("What is 12 / 4?", "What is 12 * 4?"),
    ("👍", "👎"),
]

# Found by a review when all lists above had passed, and more in the same spirit. Because of them
# signature() has so few harmless words now.
REVIEW_DIFFERENT = [
    ("Is .5 kg of rice enough for two people?", "Is 5 kg of rice enough for two people?"),
    ("Refund .5 of the order", "Refund 5 of the order"),
    ("Balance is (500)", "Balance is 500"),
    ("Mujhe do pizza chahiye", "Mujhe pizza chahiye"),
    ("Mera do pizza cancel karo", "Mera pizza cancel karo"),
    ("Do biryani order karna hai", "Biryani order karna hai"),
    (
        "Can I still order dinner from the hotel kitchen at 12 am?",
        "Can I still order dinner from the hotel kitchen at 12?",
    ),
    ("Transfer 500 rupees to Rahul for Priya", "Transfer 500 rupees for Rahul to Priya"),
    ("Did you pay for Rahul?", "Did you pay Rahul?"),
    ("Can I order food for Rahul?", "Can I order food with Rahul?"),
    ("Which is right, a hour or an hour?", "Which is right, an hour or a hour?"),
    ("Fix the grammar in he are going to school", "Fix the grammar in he is going to school"),
    ("Is he are going to school correct English?", "Is he is going to school correct English?"),
    ("Proofread I am going to the school", "Proofread I am going to a school"),
    ("Proofread I am going to the school", "Proofread I am going to school"),
    ("Will you ship my parcel to US?", "Will you ship my parcel to us?"),
    ("Is vitamin A safe in pregnancy?", "Is vitamin safe in pregnancy?"),
    ("What is the price of Apple?", "What is the price of an apple?"),
    ("Is my refund cancelled?", "Can my refund be cancelled?"),
    ("Tell me a joke", "What is a joke?"),
    ("Can you give me a refund?", "What is a refund?"),
    ("Show me my order", "What is my order?"),
    ("Give me the menu", "Explain the menu"),
    ("What is my name?", "What is the name?"),
    ("Cancel my order", "Cancel the order"),
    ("Mujhe hi chahiye", "Mujhe chahiye"),
    ("Is it OK?", "Is it?"),
    ("Order 2 or 3 thalis", "Order 2 and 3 thalis"),
    ("Do I get some free food?", "Do I get free food?"),
    ("Is the temperature -5?", "Is the temperature 5?"),
    ("Is IT open?", "Is it open?"),
    ("Tell me about WHO", "Tell me about who"),
    ("What is open now?", "Is it open now?"),
]

# Written after the last change of signature(). Nothing was changed because of these.
FRESH_SAME = [
    ("How do I update my email address?", "How can I change my email address?"),
    ("What is the weather in Mumbai?", "What's the weather in Mumbai?"),
    ("What is the refund time for card payments?", "Tell me the refund time for card payments"),
    ("Explain photosynthesis", "What is photosynthesis?"),
    ("How do I apply a promo code?", "Hello, how can I apply a promo code?"),
    ("Which dishes are vegan?", "What dishes are vegan?"),
    ("Who is the CEO of Tomato?", "Who is Tomato's CEO?"),
    ("How do I cancel my subscription?", "Please cancel my subscription"),
    ("What is the largest planet?", "Which planet is the largest?"),
    ("Do you accept UPI?", "Can I pay with UPI?"),
    ("How long is the wait?", "How much time is the wait?"),
    ("What are the ingredients of pesto?", "Can you please tell me the ingredients of pesto?"),
    ("How to boil an egg?", "How do I boil an egg?"),
    ("When does the kitchen close?", "What time does the kitchen close?"),
    ("Mera order kahan hai?", "Order kahan hai mera?"),
]
FRESH_DIFFERENT = [
    ("What is the largest planet?", "What is the smallest planet?"),
    ("What is the tip for?", "What is the tip?"),
    ("Is the order from 7 pm late?", "Is the order from 7 am late?"),
    ("Explain the bill", "Explain the menu"),
    ("How do I add a rider?", "How do I add an address?"),
    ("Show me what is open", "What is open 24 hours?"),
    ("Is 0.5 a refund?", "Is 0.05 a refund?"),
    ("Mujhe ek pizza chahiye", "Mujhe do pizza chahiye"),
    ("I want to order now", "I want to order later"),
    ("Can I speak to Asha?", "Can Asha speak to me?"),
    ("Who is the owner?", "Who was the owner?"),
    ("Send it to my home", "Send it from my home"),
    ("Is coke in the combo?", "Is the coke a combo?"),
    ("Add 2 x 3 naan", "Add 3 x 2 kulcha"),
    ("What is C?", "What is C++?"),
    ("What is the total of 12 and 13?", "What is the total of 12 or 13?"),
    ("Tell me what I ordered", "Tell me what you ordered"),
    ("Are you a robot?", "Am I a robot?"),
    ("Update my order", "Update the rider"),
    ("The food was not bad", "The food was bad"),
    ("How do I please the customer?", "How do I the customer?"),
    ("Is thanks enough?", "Is enough?"),
    ("Tell me your price", "Tell me the price"),
    ("How do I leave a review?", "How do I leave?"),
    ("What is the point?", "What is a point?"),
]

THRESHOLDS = [0.98, 0.95, 0.93, 0.92, 0.91, 0.9, 0.89, 0.88, 0.86, 0.84, 0.8]


def measure(same: list[tuple[str, str]], different: list[tuple[str, str]]) -> None:
    def compare(pairs: list[tuple[str, str]]) -> list[tuple[float, bool, str, str]]:
        """How similar, and whether the signatures allow a hit at all. The most similar first."""
        return sorted(
            (
                (
                    float(embed.embed(one) @ embed.embed(two)),
                    cache.signature(one) == cache.signature(two) != "",
                    one,
                    two,
                )
                for one, two in pairs
            ),
            reverse=True,
        )

    good, bad = compare(same), compare(different)
    for name, results in (("same", good), ("different", bad)):
        for similarity, allowed, one, two in results:
            verdict = "similarity decides" if allowed else "other words"
            print(f"{name:9} {similarity:.3f} {verdict:18} {one}  |  {two}")

    print("\n            same question, hit     another question, hit")
    print("threshold   alone  with signature  alone  with signature")
    for bar in THRESHOLDS:
        cells = []
        for results in (good, bad):
            above = [allowed for similarity, allowed, *_ in results if similarity >= bar]
            cells += [len(above), sum(above)]
        print("{:9.2f}   {:5} {:9}        {:5} {:9}".format(bar, *cells))
    print(f"of          {len(good):5} {len(good):9}        {len(bad):5} {len(bad):9}\n")


if __name__ == "__main__":
    measure(SAME, DIFFERENT)
    print("---- pairs written afterwards")
    measure(UNSEEN_SAME, UNSEEN_DIFFERENT)
    print("---- pairs from the review")
    measure([], REVIEW_DIFFERENT)
    print("---- pairs written after the last change")
    measure(FRESH_SAME, FRESH_DIFFERENT)
