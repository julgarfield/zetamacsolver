import time
import numpy as np
import cv2 as cv
from mss import MSS
from pathlib import Path
from collections import namedtuple
import pyautogui
pyautogui.PAUSE = 0
from pynput import keyboard

#screen size for pyautogui
screenWidth, screenHeight = pyautogui.size()

#change this if its not picking up numbers:
sensitivity = 0.9

#numbers and symbols folder paths
nums_folder = Path("numbers")
syms_folder = Path("symbols")

#test image
sample_problem = Path("sampleproblems/158-80.png")

#use namedtuple objects to later pass into nms to settle overlaps
instance = namedtuple('Instance', ["numsym", "score", "x1", "y1", "x2", "y2"])

def pracprobs(img_path):
    pp_array_gray = cv.imread(img_path, cv.IMREAD_GRAYSCALE)
    return pp_array_gray

def on_press(key):
    global running
    if key == keyboard.Key.esc:
        print("Stopping automation...")
        running = False
        return False

def findStartButton():
    startbuttonimg = Path("nonsolvingimgs/startbutton.jpg")
    startbuttonimg = cv.imread(startbuttonimg, cv.IMREAD_GRAYSCALE)
    starttemp_h, starttemp_w = startbuttonimg.shape[:2]
    startButtonFound = False
    while (not startButtonFound) and running:
        with MSS() as sct:
            screenshot = sct.grab(sct.monitors[0])
        start_array = np.array(screenshot)
        # cv.imwrite("output.jpg", start_array)
        start_array_gray = cv.cvtColor(start_array, cv.COLOR_BGR2GRAY)
        start_res = cv.matchTemplate(start_array_gray, startbuttonimg, cv.TM_CCOEFF_NORMED)
        min_val, max_val, min_loc, (x,y) = cv.minMaxLoc(start_res)
        x += (starttemp_w/2)
        y += (starttemp_h/2)
        print(max_val)
        print(x, y)
        if max_val > 0.7:
            pyautogui.moveTo(x, y)
            pyautogui.click()
            startButtonFound = True
            return

def screenie(top = 363, left = 530, width = 200, height = 70):
    #grab the screenshot
    with MSS() as sct:
        bounding_box = {'top': top, 'left': left, 'width': width, 'height': height}
        screenshot = sct.grab(bounding_box)

    #convert ss to numpy array
    ss_array = np.array(screenshot)
    # cv.imwrite("outpit.jpg", ss_array)
    #grayscale
    ss_array_gray = cv.cvtColor(ss_array, cv.COLOR_BGR2GRAY)
    
    return ss_array_gray

def iou(instanceA, instanceB): #Intersection over Union
    left_edge = max(instanceA.x1, instanceB.x1)
    right_edge = min(instanceA.x2, instanceB.x2)
    bottom_edge = min(instanceA.y2, instanceB.y2)
    top_edge = max(instanceA.y1, instanceB.y1)
    overlap_width = max(0, right_edge - left_edge)
    overlap_height = max(0, bottom_edge - top_edge)
    intersection = overlap_width * overlap_height
    if intersection == 0:
        return 0
    area_A = (instanceA.x2 - instanceA.x1) * (instanceA.y2 - instanceA.y1)
    area_B = (instanceB.x2 - instanceB.x1) * (instanceB.y2 - instanceB.y1)
    union = area_A + area_B - intersection
    intersection_over_union = intersection/union
    return intersection_over_union

def nms(template_h, template_w, label, array, thresh):
    #use noise max suppression (NMS) = remove the double counting of #s causing semantic error
    locs = np.where(array >= thresh)
    instances = [] #make list of instances
    for x1, y1 in zip(*locs[::-1]):
        score = array[y1, x1]
        inst = instance(label, score, x1, y1, x2 = x1 + template_w, y2 = y1 + template_h)
        instances.append(inst)

    saved_instances = []
    while len(instances) > 0:
        best_instance = max(instances, key=lambda instanc: instanc.score)
        saved_instances.append(best_instance)
        instances.remove(best_instance)
        remaining_instances = []
        for instan in instances:
            current_iou = iou(best_instance, instan)
            if current_iou <= 0.3:
                remaining_instances.append(instan)
        instances = remaining_instances
    
    return saved_instances #list of objects that have been through iou, so position is final

def graytempmatch(grayarray): #template matching to find numbers and symbols in equation
    #numbers:
    post_iou_num_instances = []
    for img in nums_folder.glob("*.jpg"):
        template = cv.imread(img, cv.IMREAD_GRAYSCALE)
        numtemp_h, numtemp_w = template.shape[:2]
        current_num = img.name[3]
        num_res = cv.matchTemplate(grayarray, template, cv.TM_CCOEFF_NORMED)
        print(np.max(num_res))
        post_iou_num_instances.extend(nms(numtemp_h, numtemp_w, current_num, num_res, sensitivity))

    #symbols:
    name_to_sym = {"symplus.jpg" : "+", "symsub.jpg" : "-", "symmult.jpg" : "*", "symdiv.jpg" : "/"}

    post_iou_sym_instances = []
    for img in syms_folder.glob("*.jpg"):
        template = cv.imread(img, cv.IMREAD_GRAYSCALE)
        symtemp_h, symtemp_w = template.shape[:2]
        current_sym = name_to_sym[img.name]
        sym_res = cv.matchTemplate(grayarray, template, cv.TM_CCOEFF_NORMED)
        post_iou_sym_instances.extend(nms(symtemp_h, symtemp_w, current_sym, sym_res, sensitivity))

    return post_iou_num_instances, post_iou_sym_instances

def puttingitalltogether(num_instances, sym_instances):
    expression_dict = {}

    all_instances = num_instances + sym_instances
    for inst in all_instances:
        expression_dict[inst.x1] = inst.numsym

    #sort into full expression and turn into string
    sorted_expression = dict(sorted(expression_dict.items()))
    expression_str = "".join(sorted_expression.values())
    return expression_str

#main loop
# problem = pracprobs(sample_problem)
# number_instances, symbol_instances = graytempmatch(problem)
# fullexpression = puttingitalltogether(number_instances, symbol_instances)
# answer = str(eval(fullexpression)) #compute answer
# print(answer)
running = True
listener = keyboard.Listener(on_press=on_press)
listener.start()
findStartButton()
while running:
    problem = screenie()
    # time.sleep(0.1)
    number_instances, symbol_instances = graytempmatch(problem)
    # time.sleep(0.1)
    fullexpression = puttingitalltogether(number_instances, symbol_instances)
    if "/" in fullexpression and "-" in fullexpression:
        fullexpression = fullexpression.replace("-", "")
    # print(fullexpression)
    if fullexpression and fullexpression[-1] in ("+", "-", "*", "/", "="):
        fullexpression = fullexpression[:-1]
    # print(fullexpression)
    # time.sleep(0.1)
    try:
        answer = str(int(eval(fullexpression))) #compute answer
    except SyntaxError:
        print(fullexpression)
        print("Invalid expression")
        continue
    # time.sleep(0.1)
    # print(answer)
    pyautogui.write(answer)