
/**
* DHTML Javascript Library
*
* @copyright 2004-2006 MGE UPS SYSTEMS
* @author Luc DESCOTILS
* @(#) $Id: dhtml.js,v 1.2.8.1 2007/09/24 09:14:08 gmz Exp $
*/
/// View object list
objectList = new Array();
var globalZIndex = 1;
zIndexOffset = new Array();
zIndexOffset["ground"] = 0;
zIndexOffset["object"] = 1000;
zIndexOffset["layer"] = 2000;
zIndexOffset["tbox"] = 3000;
zIndexOffset["drag"] = 4000;
scaleFactor = 1;
lockDate = 0;
// Declare globals events handlers
window.onresize = resizeWindow;
window.onerror = showError;
viewEditMode = false; // Used only in EPM
function showError(message, file ,line)
{
alert("Error: " + message + "\nFile: " + file + "\nLine: " + line);
}
/**
* Execute DHTML MGE language command
*/
function dhtmlExecute(commandBlock, document)
{
// window.prompt('dhtmlExecute', commandBlock);//JLP
if(typeof commandBlock == "undefined" || commandBlock == "") return;
var errorCount = 0;
var lastErrorCount = 0;
var commandList = commandBlock.split("\n");
// Loop while there is error and errorCount is decreasing
do
{
lastErrorCount = errorCount;
errorCount = 0;
for(var iCommandLine = 0; iCommandLine < commandList.length; iCommandLine++)
{
// Parse object description
if(commandList[iCommandLine] != null)
{
var object = new Object();
var command = parseCommand(commandList[iCommandLine], object);
if(command == "SET")
{
if(setObject(object)) commandList[iCommandLine] = null;
else errorCount ++;
}
else if(command == "UNSET")
{
deleteObject(object.id);
}
}
}
}
while(errorCount > 0 && errorCount != lastErrorCount);
}
/**
* Parse DHTML command line
*/
function parseCommand(commandLine, object)
{
// Split command line
var cmdList = commandLine.split(";");
//object = new Array();
var command = cmdList[0];
for(var iCmd = 1; iCmd < cmdList.length; iCmd ++)
{
if(cmdList[iCmd] != "")
{
var parameterPos = cmdList[iCmd].indexOf("=");
if(parameterPos > 0)
{
object[cmdList[iCmd].substring(0, parameterPos)] = cmdList[iCmd].substring(parameterPos + 1, cmdList[iCmd].length);
}
}
}
return command;
}
/**
* This function unescape string that is made compatible for DHTML transmission
*/
function unescapeDHTML(str)
{
if(typeof str == "string")
{
str = str.replace(/\#22/g,"\"");
str = str.replace(/\#2C/g,",");
str = str.replace(/\#39/g,"'");
str = str.replace(/\#3A/g,":");
str = str.replace(/\#3B/g,";");
}
return str;
}
/**
* This function escape string that is made compatible for DHTML transmission
*/
function escapeDHTML(str)
{
if(typeof str == "string")
{
str = str.replace(/\"/g,"#22");
str = str.replace(/\,/g,"#2C");
str = str.replace(/\'/g,"#39");
str = str.replace(/\:/g,"#3A");
str = str.replace(/\;/g,"#3B");
}
return str;
}
/**
* Set DHTML object
*/
function setObject(object)
{
// Insert DOM element if doesn't already exists
if(!objectList[object.id])
{
if(!createObject(object)) return false;
}
else
{
var updateObject = objectList[object.id];
// Copy all object parameters
for(var property in object) updateObject[property] = object[property];
object = updateObject;
}
// Manage object lock during edition
/*
if(object.lockDate && object.lockDate != 0 && object.lockDate > updateLockDate)
{
object.lockDate = 0;
return true;
}
object.lockDate = 0;
*/
// Set object commons attributes
setObjectPosition(object);
setObjectImage(object);
setObjectCommand(object);
// Specific object constructors
if(object.type == "flow") setObjectFlow(object);
//else if(object.type == "plug" && !viewEditMode) setObjectPlug(object);
else if(object.type == "label") setObjectLabel(object);
else if(object.type == "combo") setObjectCombo(object);
else if(object.type == "edit") setObjectEdit(object);
else if(object.type == "button") setObjectButton(object);
else if(object.type == "layer") setObjectLayer(object);
else if(object.type == "toolbox" && viewEditMode) setObjectToolbox(object);
else if(object.type == "view") setObjectView(object);
return true;
}
/**
*
*/
function createObject(object)
{
objectList[object.id] = object;
if(typeof object.type != "undefined" && object.type != "view")
{
// Create element in DOM
var parent;
if(object.parentID)
parent = document.getElementById(object.parentID);
else
parent = document.getElementsByTagName("BODY").item(0);
// If the parent doesn't exist yet
if(!parent) return false;
// Set object main attributes
object.zIndex = globalZIndex ++;
object.gridOffsetX = (typeof object.gridOffsetX == "undefined") ? 0 : parseInt(object.gridOffsetX);
object.gridOffsetY = (typeof object.gridOffsetY == "undefined") ? 0 : parseInt(object.gridOffsetY);
if(typeof object.gridStep == "undefined") object.gridStep = 10;
// Create new DOM element
var newElement = document.createElement("DIV");
newElement.id = object.id;
newElement.style.zIndex = object.zIndex;
//JLP if(viewEditMode) addDragTrack(newElement, sendUpdate);
parent.appendChild(newElement);
object.element = newElement;
}
//objectList[object.id] = object; // LDE
return true;
}
/**
* Set label DOM element
*/
function setObjectLabel(object)
{
var element = object.element;
if(element)
{
if(object.className) element.className = object.className;
element.innerHTML = unescapeDHTML(object.label);
}
}
/**
* Set label DOM element
*/
function setObjectEdit(object)
{
var element = object.element;
if(element)
{
if(object.className) element.className = object.className;
element.innerHTML = "<INPUT id='" + object.id + "' type='text' style='width:100%' />";
element.childNodes[0].value = unescapeDHTML(object.value);
// onChange
if(object.onChange)
{
function onObjectEditKeyPress(event)
{
var keyCode;
if(window.event) keyCode = window.event.keyCode;
else if(event) keyCode = event.keyCode;
if(keyCode == 13) this.blur();
if(keyCode == 27)
{
this.value = objectList[this.id].value;
this.blur();
}
/*
var key;
for(p in event) key += p + ": " + event[p] + "\n"
alert(key);
*/
}
function onObjectEditChange(event)
{
var object = objectList[this.id];
objectList[this.id].value = this.value;
if(object && object.onChange != "")
{
eval(object.onChange + ";");
}
}
element.childNodes[0].onchange = onObjectEditChange;
element.childNodes[0].onkeypress = onObjectEditKeyPress;
element.childNodes[0].ondblclick = cancelEvent;
element.style.cursor = "text";
object.drag = "none";
}
}
}
/**
* Set combo DOM element
*/
function setObjectCombo(object)
{
var element = object.element;
if(element)
{
if(object.className) element.className = object.className;
var combo;
//var list = new Array("E1:Element 1", "E2:Element 2", "E3:Element 3");
if(typeof object.list != "undefined")
{
var list = object.list.split(",");
combo = "<SELECT id='" + object.id + "' style='width:100%'>";
for(iList in list)
{
var option = list[iList].split(":");
var selected = (object.selected == option[0]) ? "selected" : "";
combo += "<OPTION value='" + option[0] + "' " + selected + ">" + unescapeDHTML(option[1]) + "</OPTION>";
}
combo += "</SELECT>";
element.innerHTML = combo;
// onChange
if(object.onChange)
{
function onObjectComboChange(event)
{
var object = objectList[this.id];
if(objectList[this.id].selected != this.value)
{
objectList[this.id].selected = this.value;
if(object && object.onChange != "")
{
eval(object.onChange + ";");
}
}
}
element.childNodes[0].onchange = onObjectComboChange;
object.drag = "none";
}
}
}
}
/**
* Set button DOM element
*/
function setObjectButton(object)
{
var element = object.element;
if(element && typeof(object.img) == "undefined")
{
var button = "<CENTER><INPUT type='button' value='" + object.name + "' style='width:100%'/></CENTER>";
element.innerHTML = button;
}
object.drag = "none";
}
/**
* Set specifics layers properties
*/
function setObjectLayer(object)
{
var element = object.element;
if(!element) return;
if(object.show == 1)
{
if(object.className)
{
element.className = object.className;
if(object.className.search(/popup.+/) != -1)
element.style.zIndex = object.zIndex + zIndexOffset["layer"];
}
if(viewEditMode)// && object.drag != ""
{
}
}
else
{
object.zIndex = zIndexOffset["ground"];
element.style.zIndex = zIndexOffset["ground"];
}
}
/**
* Set specifics flow properties
*/
function setObjectFlow(object)
{
object.isHorizontal = (object.w - object.h) > 0;
object.gridOffsetX = object.isHorizontal ? 0 : -2;
object.gridOffsetY = object.isHorizontal ? -2 : 0;
if(viewEditMode && object.img != "none")
{
//object.element.onmousemove = dragObj.trackCursor;
if(object.isHorizontal)
{
object.element.className = "editFlowH";
}
else
{
object.element.className = "editFlowV";
}
}
}
/**
* Set specifics flow properties
*/
function setObjectPlug(object)
{
object.element.style.zIndex = zIndexOffset["ground"];
if(typeof object.state == "undefined" || object.state == 0)
object.img = "images/synoptic/plug_nc.gif";
else if(object.state > 1)
object.img = "images/synoptic/plug_on.gif";
else
object.img = "images/synoptic/plug_off.gif";
setObjectImage(object);
}
/**
* Set specifics view properties
*/
function setObjectView(object)
{
object.element = document.getElementsByTagName("BODY").item(0);
if(typeof object.background != "undefined")
{
if(object.background == "" && viewEditMode)
{
object.element.background = "images/synoptic/grid.gif";
object.element.style.backgroundRepeat = "";
}
else
{
object.element.background = object.background;
object.element.style.backgroundRepeat = "no-repeat";
}
}
if(viewEditMode)
{
function onViewClick(event)
{
tboxEditProperties("view");
cancelEvent(event);
}
object.element.onclick = onViewClick;
//window.onclick = onViewClick;
}
}
/**
* Set DOM element position, size, grid settings and visibility
*/
function setObjectPosition(object)
{
var element = object.element;
if(!element) return;
element.style.position = "absolute";
// Cancel update if popup is opened by user
if(object.state == "popupClosed" && element.popupAction == "openPopup")
object.state = "popupOpened";
if(typeof object.x != "undefined")
{
object.x = parseInt(object.x);
object.absX = ((objectList[object.parentID] && objectList[object.parentID].absX) ? objectList[object.parentID].absX : 0 ) + object.x;
if(parseInt(element.style.left) != (object.x * scaleFactor)) element.style.left = (object.x * scaleFactor) + "px";
}
if(typeof object.y != "undefined")
{
object.y = parseInt(object.y);
object.absY = ((objectList[object.parentID] && objectList[object.parentID].absY) ? objectList[object.parentID].absY : 0 ) + object.y;
//element.style.top = object.y + "px";
if(parseInt(element.style.top) != (object.y * scaleFactor)) element.style.top = (object.y * scaleFactor) + "px";
}
if(object.w > 0)
{
object.w = parseInt(object.w);
var w = object.w;
if(object.state == "popupClosed")
w = 0;
if(parseInt(element.style.width) != (w * scaleFactor))
{
element.style.width = (w * scaleFactor) + "px";
if(element.firstChild && element.firstChild.width) element.firstChild.width = (w * scaleFactor);
// Size correction for IE PNG
if(element.firstChild && element.firstChild.nodeName == "SPAN") element.firstChild.style.width = element.style.width;
}
}
if(object.h > 0)
{
object.h = parseInt(object.h);
var h = object.h;
if(object.state == "popupClosed")
h = 0;
if(object.state == "tboxClosed") h = 25;
if(parseInt(element.style.height) != (h * scaleFactor))
{
element.style.height = (h * scaleFactor) + "px";
if(element.firstChild && element.firstChild.height) element.firstChild.height = (h * scaleFactor);
// Size correction for IE PNG
if(element.firstChild && element.firstChild.nodeName == "SPAN") element.firstChild.style.height = element.style.height;
}
}
element.style.overflow = "hidden";
element.style.visibility = (object.state == "popupClosed" || object.state == "panelClosed") ? "hidden" : "";
}
/**
* Set DOM element image and name
*/
function setObjectImage(object)
{
var element = object.element;
if(!element) return;
// DOM element image
if(object.img)
{
if(!element.firstChild)
{
var content= "<IMG src='" + object.img + "' ";
if(object.w > 0) content += "width='" + (object.w * scaleFactor) + "px' ";
if(object.h > 0) content += "height='" + (object.h * scaleFactor) + "px'";
content += " />";
element.innerHTML = content;
element.style.display = (object.img == "none") ? "none" : "block";
object.loadedImg = object.img;
if(typeof convertPNG != "undefined") convertPNG(element.childNodes[0]);
}
else
{
if(element.childNodes[0].src == "" || object.loadedImg != object.img)
{
element.childNodes[0].src = object.img;
element.style.display = (object.img == "none") ? "none" : "block";
if(typeof convertPNG != "undefined") convertPNG(element.childNodes[0]);
object.loadedImg = object.img;
}
}
}
}
/**
* Set DOM element command
*/
function setObjectCommand(object)
{
var element = object.element;
if(!element) return;
// onClick
if(object.onClick || viewEditMode)
{
object.onClick = unescapeDHTML(object.onClick);
function onObjectClick(event)
{
var object = objectList[this.id];
if(object)
{
if(viewEditMode)
{
tboxEditProperties(this.id);
cancelEvent(event);
}
if(object.onClick != "" && (!viewEditMode || object.type == "button"))
{
eval(object.onClick + ";");
cancelEvent(event);
}
}
}
element.onclick = onObjectClick;
if(object.onClick && !viewEditMode) element.style.cursor = "pointer";
}
// onDblClick
if(object.onDblClick)
{
object.onDblClick = unescapeDHTML(object.onDblClick);
function onObjectDblClick(event)
{
var object = objectList[this.id];
if(object && object.onDblClick != "")
{
eval(object.onDblClick + ";");
cancelEvent(event);
return false;
}
}
element.ondblclick = onObjectDblClick;
}
// onRClick
if(object.onRClick)
{
object.onRClick = unescapeDHTML(object.onRClick);
function onObjectRClick(event)
{
var object = objectList[this.id];
if(object && object.onRClick != "")
{
eval(object.onRClick + ";");
cancelEvent(event);
return false;
}
}
element.oncontextmenu = onObjectRClick;
}
// onMouseOver
if(object.onMouseOver)
{
object.onMouseOver = unescapeDHTML(object.onMouseOver);
function onObjectMouseOver(event)
{
var object = objectList[this.id];
if(object && object.onMouseOver != "")
{
eval(object.onMouseOver + ";");
cancelEvent(event);
return false;
}
}
element.onmouseover = onObjectMouseOver;
}
// onMouseOut
if(object.onMouseOut)
{
object.onMouseOut = unescapeDHTML(object.onMouseOut);
function onObjectMouseOut(event)
{
var object = objectList[this.id];
if(object && object.onMouseOut != "")
{
eval(object.onMouseOut + ";");
cancelEvent(event);
return false;
}
}
element.onmouseout = onObjectMouseOut;
}
// onMouseOut
if(object.popupLayer)
{
function onPopupDblClick(event)
{
var object = objectList[this.id];
if(object && object.popupLayer != "")
{
shrinkLayer(object.popupLayer, "stickPopup");
if(viewEditMode) tboxEditProperties(this.id);
cancelEvent(event);
return true;
}
}
function onPopupMouseOver(event)
{
var object = objectList[this.id];
if(object && object.popupLayer != "")
{
shrinkLayer(object.popupLayer, "openPopup");
cancelEvent(event);
return false;
}
}
function onPopupMouseOut(event)
{
var object = objectList[this.id];
if(object && object.popupLayer != "")
{
shrinkLayer(object.popupLayer, "closePopup");
cancelEvent(event);
return false;
}
}
element.ondblclick = onPopupDblClick;
element.onmouseout = onPopupMouseOut;
element.onmouseover = onPopupMouseOver;
}
}
/**
* Set specifics layers properties
*/
function shrinkLayer(objectId, action)
{
//window.status = action + " " + objectId;
var object = objectList[objectId];
if(object)
{
object.element.popupAction = action;
if(action == "openPopup")
{
if(typeof object.sw == "undefined")
{
object.sw = parseInt(object.element.style.width);
object.sh = parseInt(object.element.style.height);
}
if(object.state != "popupSticked") object.state = "popupOpened";
// Put Layer on the top
object.element.style.zIndex = globalZIndex + zIndexOffset["layer"];
var delay = 500;
if(viewEditMode) delay = 1500;
window.setTimeout("sizeLayer('" + object.id + "', " + object.w + ", " + object.h + ", 10);", delay);
}
else if(action == "closePopup")
{
if(object.state != "popupSticked")
{
object.state = "popupClosed";
sizeLayer(object.id, 0, 0, 10);
}
// Restore Layer zIndex
object.element.style.zIndex = object.zIndex + zIndexOffset["layer"];
}
else if(action == "stickPopup")
{
object.state = (object.state == "popupSticked") ? "popupClosed" : "popupSticked";
if(object.state == "popupSticked")
{
object.element.className = "popupSticked";
}
else
{
object.element.className = "popupFly";
}
//JLP sendUpdate("SET;id=" + object.id + ";state=" + object.state + ";className=" + object.element.className + ";\n");
}
else if(action == "openTBox")
{
if(typeof object.sw == "undefined")
{
object.sw = parseInt(object.element.style.width);
object.sh = parseInt(object.element.style.height);
}
object.state = "tboxOpened";
sizeLayer(object.id, object.w, object.h, 10);
//JLP sendUpdate("SET;id=" + object.id + ";state=" + object.state + ";className=" + object.element.className + ";\n");
}
else if(action == "closeTBox")
{
object.sw = object.w;
object.sh = object.h;
object.state = "tboxClosed";
sizeLayer(object.id, object.w, 25, 10);
//JLP sendUpdate("SET;id=" + object.id + ";state=" + object.state + ";className=" + object.element.className + ";\n");
}
}
}
/**
* Set specifics layers size
*/
function sizeLayer(objectId, w, h, step)
{
if(viewEditMode && dragObj.object != null) return;
if(step > 0)
{
var object = objectList[objectId];
if(object == null) return;
if(typeof object.sw == "undefined") return; // Cancel size layer
if((w - object.sw) > 0 && (object.state == "popupClosed")) return; // Cancel openPopup
object.sw += (w - object.sw) / step;
object.sh += (h - object.sh) / step;
object.element.style.height = object.sh + "px";
object.element.style.width = object.sw + "px";
object.element.style.visibility = (object.sw > 0) ? "" : "hidden";
step --;
window.setTimeout("sizeLayer('" + objectId + "', " + w + ", " + h + ", " + step + ");", 10);
}
}
/**
* Retrieve object from its position
*/
function findObjectParent(object)
{
delete object.newParentID;
var parent = findContainer(object.id, object.absX, object.absY, object.w, object.h);
if(parent != null) object.newParentID = parent.id;
}
/**
* Retrieve object from its position
*/
function findContainer(id, x, y, w, h)
{
var container = null;
var containerType = "";
for(objectName in objectList)
{
var testedObject = objectList[objectName];
if(
((testedObject.type == "layer" && containerType != "toolbox")
|| testedObject.type == "toolbox")
&& (testedObject.id != id)
&& (testedObject.absX <= x)
&& (testedObject.absY <= y)
&& (testedObject.absX + testedObject.w >= x + w)
&& (testedObject.absY + testedObject.h >= y + h)
)
{
container = testedObject.id;
containerType = testedObject.type;
}
}
return container;
}
/**
* Copy object and all its childs
*/
function copyObject(object, parentID)
{
if(object.srcId)
{
// Copy object attributes
var command = new Object();
for(attribute in object)
{
command[attribute] = object[attribute];
}
// Retrieve path and object name in object ID.
var objectPathPos = object.srcId.lastIndexOf(".");
var objectPath = "";
var objectName = "";
if(objectPathPos > 0)
{
objectPath = object.srcId.substring(0, objectPathPos);
objectName = object.srcId.substring(objectPathPos + 1);
}
else
{
objectPath = "";
objectName = object.srcId;
}
if(parentID == null)
{
// Create new object ID if parent is null
var index = 1;
var newPath = "";
var newID = "";
do
{
if(objectPath != "") newID = objectPath + "[" + index + "]." + objectName;
else newID = objectName + "[" + index + "]";
index ++;
}
while(objectList[newID]);
}
else
{
newID = parentID + "." + objectName;
}
command.id = newID;
// Change copy to move if necessary
if(object.drag == "copy") command.drag = "move";
else if(object.drag == "copyMoveable") command.drag = "move";
// Change parent attributes
if(parentID)
{
command.parentID = parentID;
}
else
{
command.parentID = null;
command.x = command.absX;
command.y = command.absY;
}
// Create object
setObject(command);
// Recurse child objects creation
for(child in objectList)
{
if(objectList[child].parentID == object.id)
{
copyObject(objectList[child], command.id);
}
}
return(objectList[command.id]);
}
return(null);
}
/**
*
*/
function deleteObject(objectId)
{
var object = objectList[objectId];
if(object)
{
// Remove DOM node
var parent;
if(object.parentID) parent = document.getElementById(object.parentID);
else parent = document.getElementsByTagName("BODY").item(0);
// Remove all childs if any
for(child in objectList)
{
if(objectList[child].parentID == object.id)
{
deleteObject(child);
}
}
if(parent)
{
var element = document.getElementById(objectId);
if(element != null) parent.removeChild(element);
// Remove object
delete objectList[objectId];
}
}
}
/**
* Scan all childs and call callBackFunction on each
*/
function recurseObjectChilds(objectID, callBackFunction)
{
var command = "";
for(var iObject in objectList)
{
if(objectList[iObject].parentID == objectID)
{
command += callBackFunction(objectList[iObject].id);
command += recurseObjectChilds(objectList[iObject].id, callBackFunction);
}
}
return command;
}
/**
* Cancel event propagation to rear elements
*/
function cancelEvent(event)
{
if(!event) var event = window.event
// handle event
event.cancelBubble = true;
if(document.addEventListener)
{
event.preventDefault();
}
}
/**
*
**/
function showWaitingMessage(showState)
{
var waitMessageBox = document.getElementById("waitMessageBox");
if(waitMessageBox == null)
{
waitMessageBox = document.createElement("DIV");
document.getElementsByTagName("BODY").item(0).appendChild(waitMessageBox);
waitMessageBox.id = "waitMessageBox";
waitMessageBox.className = "waitMessage";
waitMessageBox.style.position = "fixed";
waitMessageBox.style.left = "10px";
waitMessageBox.style.top = "10px";
waitMessageBox.style.width = "170px";
waitMessageBox.style.height = "27px";
waitMessageBox.style.zIndex = 10000;
waitMessageBox.innerHTML = "<TABLE width='100%'><TR><TD><IMG src='images/wait.png' /></TD><TD class='waitMessage'><B>" + waitMsg + "</B></TD></TR></TABLE>";
}
waitMessageBox.style.display = showState ? "block" : "none";
}
function trackResize()
{
// Declare globals events handlers
window.onresize = resizeWindow;
}
function resizeWindow()
{
//@JSD_EVAL "resize"
/*
if(window.innerWidth)
postHTTP("testAjax.php", "resize " + window.name + " / " + window.innerWidth + " / " + window.innerHeight);
else
postHTTP("testAjax.php", "resize " + window.name + " / " + document.body.offsetWidth + " / " + document.body.offsetHeight);
*/
}
