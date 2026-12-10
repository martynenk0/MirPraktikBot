from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t,d in row] for row in rows
    ])

def main_menu():
    return kb([
      [("Бесплатные практики","free:list"),("Платные практики","paid:list")],
      [("Обо мне","about"),("Мои практики","mine")],
      [("Связаться с Анной","contact"),("Настройки напоминаний","reminders")]
    ])

def back_menu():
    return kb([[("В главное меню","home")]])

def free_menu():
    return kb([
      [("Молитва-активация","free:activation")],
      [("Звукокод «Расслабление»","free:relaxation")],
      [("Звукокод «Погружение»","free:pogruzhenie")],
      [("В главное меню","home")]
    ])

def paid_menu():
    return kb([
      [("Звукокод «Заземление» — 888 ₽","paid:grounding")],
      [("Онлайн-сессия + персональный звукокод","paid:session")],
      [("Арома-звуковая капсула «Интуиция»","paid:intuition")],
      [("В главное меню","home")]
    ])

def feedback_menu():
    return kb([
      [("Стало спокойнее","fb:calm"),("Почувствовал(а) изменения","fb:change")],
      [("Пока не заметил(а)","fb:none"),("Хочу рассказать подробнее","fb:detail")]
    ])

def payment_menu():
    return kb([[("Я оплатил(а)","pay:claim")],[("Назад","paid:grounding")]])

def admin_payment(request_id):
    return kb([[("Подтвердить","admin:approve:"+str(request_id)),("Отклонить","admin:reject:"+str(request_id))]])

def payment_start_menu():
    return kb([[("Перейти к оплате","pay:details")],[("Назад","paid:list")]])
